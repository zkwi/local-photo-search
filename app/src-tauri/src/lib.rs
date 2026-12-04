//! 本地照片搜索的桌面外壳：首次运行时用 uv 建好 Python 环境，再启动 Python 后端子进程，把它报告的地址交给界面。
//! 缩略图通过 asset 协议直接读本地文件，不经过 Python，避免和模型加载、搜索抢 GIL。
//! 出错时只报代码（code）和原始信息（detail），提示语由界面按当前语言显示。

use std::collections::VecDeque;
use std::io::{BufRead, BufReader, ErrorKind, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use serde::Serialize;
use tauri::{AppHandle, Emitter, Manager, RunEvent};
use tauri_plugin_window_state::StateFlags;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000; // 不弹黑色控制台

/// 单行子进程输出的最大缓冲字节数：防异常输出耗尽内存，超出部分丢弃但继续排空到换行
const MAX_LINE_BYTES: usize = 64 * 1024;

/// 后端子进程及其状态；child、info、error、setup 与 generation 同锁管理，避免重启并发窗口下跨代覆盖
#[derive(Default)]
struct Backend {
    state: Mutex<BackendState>,
    /// 串行化后台重启时的旧进程终止，避免连续重启在旧进程退出前就启动新进程
    kill_guard: Arc<Mutex<()>>,
}

#[derive(Default)]
struct BackendState {
    /// 正在运行的子进程及其代数：首次准备环境时是 uv，之后是 Python 后端
    child: Option<(u64, Child)>,
    info: Option<BackendInfo>,
    error: Option<BackendError>,
    /// 首次准备环境期间的进度，准备完为 None
    setup: Option<SetupProgress>,
    /// 每次（重新）启动或退出加一；旧进程退出时代数对不上，说明是主动重启或关窗，不当作故障
    generation: u64,
}

impl Backend {
    fn lock_state(&self) -> MutexGuard<'_, BackendState> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn generation(&self) -> u64 {
        self.lock_state().generation
    }

    fn is_generation(&self, generation: u64) -> bool {
        self.lock_state().generation == generation
    }

    /// 登记当前代的子进程；若代数已过期则拒绝登记，把子进程交还调用方立即终止
    fn register_child(&self, generation: u64, child: Child, init_setup: bool) -> Result<(), Child> {
        let mut state = self.lock_state();
        if state.generation != generation {
            return Err(child);
        }
        if init_setup {
            state.setup = Some(SetupProgress::default());
        }
        let displaced = state.child.replace((generation, child));
        drop(state);
        if let Some((_, old)) = displaced {
            kill_child(old);
        }
        Ok(())
    }

    fn update_setup(&self, generation: u64, line: &str) {
        let mut state = self.lock_state();
        if state.generation == generation {
            if let Some(progress) = state.setup.as_mut() {
                progress.update(line);
            }
        }
    }

    /// 结束环境准备阶段：仅在代数匹配时清理 setup 进度并取出该代子进程
    fn finish_setup_child(&self, generation: u64) -> Option<Child> {
        let mut state = self.lock_state();
        if state.generation == generation {
            state.setup = None;
        }
        take_child_if_gen(&mut state.child, generation)
    }

    /// 仅在子进程属于指定代数时取出，避免旧线程退出时窃取新一代子进程
    fn take_child_for_generation(&self, generation: u64) -> Option<Child> {
        let mut state = self.lock_state();
        take_child_if_gen(&mut state.child, generation)
    }

    fn set_info(&self, generation: u64, info: BackendInfo) {
        let mut state = self.lock_state();
        if state.generation == generation {
            state.info = Some(info);
        }
    }

    /// 记录当前代后端异常退出；若已被新一代替换则返回 false，不再覆写状态或上报事件
    fn record_exit(&self, generation: u64, reason: &BackendError) -> bool {
        let mut state = self.lock_state();
        if state.generation != generation {
            return false;
        }
        state.info = None;
        state.error = Some(reason.clone());
        true
    }

    /// 原子递增代数、清空状态并取出待终止的旧子进程
    fn begin_restart(&self) -> (u64, Option<Child>) {
        let mut state = self.lock_state();
        state.generation += 1;
        let old_child = state.child.take().map(|(_, child)| child);
        state.info = None;
        state.error = None;
        state.setup = None;
        (state.generation, old_child)
    }

    fn current_url(&self) -> Result<Option<BackendInfo>, BackendError> {
        let state = self.lock_state();
        if let Some(err) = state.error.clone() {
            return Err(err);
        }
        Ok(state.info.clone())
    }

    fn current_setup(&self) -> Option<SetupProgress> {
        self.lock_state().setup.clone()
    }
}

fn take_child_if_gen<T>(slot: &mut Option<(u64, T)>, generation: u64) -> Option<T> {
    if slot.as_ref().is_some_and(|(g, _)| *g == generation) {
        slot.take().map(|(_, child)| child)
    } else {
        None
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
struct BackendInfo {
    url: String,
    /// 缩略图目录：界面用 asset 协议直接读这里的文件
    thumbs: Option<String>,
}

/// 后台服务没起来或退出的原因：code 对应界面文案 backend.<code>，detail 是路径或原始错误
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
struct BackendError {
    code: &'static str,
    detail: String,
}

impl BackendError {
    fn new(code: &'static str, detail: impl Into<String>) -> Self {
        Self { code, detail: detail.into() }
    }
}

/// 首次准备环境的进度：正在下载的包（如 "torch (2.4GiB)"）和 uv 输出的最后一行
#[derive(Clone, Default, Debug, PartialEq, Eq, Serialize)]
struct SetupProgress {
    downloading: Vec<String>,
    line: String,
}

impl SetupProgress {
    /// uv 不接终端时逐行报告：“Downloading torch (2.4GiB)” 记为正在下载，“Downloaded torch” 时去掉
    fn update(&mut self, line: &str) {
        if line.starts_with("warning") {
            return; // 例如装在 D 盘时 uv 提示没法和 C 盘的缓存建硬链接、改为复制：不影响结果，不当进度显示
        }
        if let Some(rest) = line.strip_prefix("Downloading ") {
            self.downloading.push(rest.to_string());
        } else if let Some(name) = line.strip_prefix("Downloaded ") {
            let name = name.split_whitespace().next().unwrap_or(name);
            self.downloading.retain(|d| d.split_whitespace().next() != Some(name));
        }
        self.line = line.to_string();
    }
}

/// 丢弃当前超长行的剩余字节直到 `\n` 或 EOF，确保管道持续排空不死锁
fn discard_until_newline<R: BufRead>(reader: &mut R) -> std::io::Result<()> {
    loop {
        let available = match reader.fill_buf() {
            Ok(buf) => buf,
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        };
        if available.is_empty() {
            return Ok(());
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            reader.consume(pos + 1);
            return Ok(());
        }
        let len = available.len();
        reader.consume(len);
    }
}

/// 按行读取子进程输出：基于 `read_until(b'\n')` + `from_utf8_lossy` 容忍非 UTF-8（如中文 Windows 的 GBK/CP936），
/// 并限制单行缓冲上限，避免无效编码中断读循环或超长行耗尽内存、导致管道写满死锁
fn for_each_lossy_line<R: BufRead>(reader: R, on_line: impl FnMut(&str)) {
    for_each_lossy_line_capped(reader, MAX_LINE_BYTES, on_line);
}

fn for_each_lossy_line_capped<R: BufRead>(mut reader: R, max_line_bytes: usize, mut on_line: impl FnMut(&str)) {
    let limit = max_line_bytes.max(1) as u64;
    let mut buf = Vec::new();
    loop {
        buf.clear();
        let read = match reader.by_ref().take(limit).read_until(b'\n', &mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(_) => break,
        };
        let hit_newline = buf.last() == Some(&b'\n');
        let drained_err = !hit_newline && read as u64 == limit && discard_until_newline(&mut reader).is_err();
        if hit_newline {
            buf.pop();
        }
        if buf.last() == Some(&b'\r') {
            buf.pop();
        }
        on_line(&String::from_utf8_lossy(&buf));
        if drained_err {
            break;
        }
    }
}

/// 项目根目录：环境变量 PHOTO_SEARCH_ROOT 优先；否则从程序所在位置往上找含 backend/server.py 的目录
/// （整个项目搬走也能找到）。不退回编译时的源码位置：那样会把开发者本机的路径写进发布的程序
fn project_root() -> Option<PathBuf> {
    if let Some(dir) = std::env::var_os("PHOTO_SEARCH_ROOT") {
        return Some(PathBuf::from(dir));
    }
    let exe = std::env::current_exe().ok()?;
    exe.ancestors().find(|d| d.join("backend").join("server.py").is_file()).map(Path::to_path_buf)
}

/// uv 建的虚拟环境里的 Python
fn venv_python(root: &Path) -> PathBuf {
    if cfg!(windows) {
        root.join(".venv").join("Scripts").join("python.exe")
    } else {
        root.join(".venv").join("bin").join("python")
    }
}

/// 环境准备完成的标记，内容是 uv.lock 的指纹。首次准备中途被打断（关窗、断网）时没有它，
/// 升级到依赖有变化的新版本时指纹对不上，这两种情况下次打开都会用 uv 补齐
fn setup_marker(root: &Path) -> PathBuf {
    root.join(".venv").join(".setup-done")
}

/// uv.lock 的指纹（64 位 FNV-1a），只用来判断依赖有没有变
fn lock_fingerprint(root: &Path) -> String {
    let bytes = std::fs::read(root.join("uv.lock")).unwrap_or_default();
    let hash = bytes.iter().fold(0xcbf2_9ce4_8422_2325_u64, |h, &b| (h ^ u64::from(b)).wrapping_mul(0x0100_0000_01b3));
    format!("{hash:016x}")
}

fn env_ready(root: &Path) -> bool {
    venv_python(root).is_file()
        && std::fs::read_to_string(setup_marker(root)).is_ok_and(|s| s.trim() == lock_fingerprint(root))
}

/// 找 uv：先找发布包里自带的，再找 PATH，最后找 uv 安装器的默认位置（刚装完 uv 时资源管理器的 PATH 可能还没更新）
fn find_uv(root: &Path) -> Option<PathBuf> {
    let name = if cfg!(windows) { "uv.exe" } else { "uv" };
    let mut dirs = vec![root.to_path_buf()];
    if let Some(path) = std::env::var_os("PATH") {
        dirs.extend(std::env::split_paths(&path));
    }
    if let Some(home) = std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" }) {
        let home = PathBuf::from(home);
        dirs.push(home.join(".local").join("bin"));
        dirs.push(home.join(".cargo").join("bin"));
    }
    dirs.into_iter().map(|d| d.join(name)).find(|p| p.is_file())
}

/// 首次运行：按 uv.lock 用 uv 建 Python 环境（下载 Python、PyTorch 等，约 3 GB），进度交给界面显示
fn setup_env(app: &AppHandle, root: &Path, generation: u64) -> Result<(), BackendError> {
    let backend = app.state::<Backend>();
    if !backend.is_generation(generation) {
        return Err(BackendError::new("setup_failed", ""));
    }
    let Some(uv) = find_uv(root) else {
        // 没有 uv，但环境已经在（开发者自己 uv sync 建的）：直接用
        return if venv_python(root).is_file() { Ok(()) } else { Err(BackendError::new("uv_missing", "")) };
    };
    // 先确认能写：解压到 Program Files 这类只读位置时，环境和索引都建不了
    let probe = root.join(".write-test");
    if std::fs::write(&probe, b"").is_err() {
        return Err(BackendError::new("root_not_writable", root.display().to_string()));
    }
    let _ = std::fs::remove_file(&probe);

    if !backend.is_generation(generation) {
        return Err(BackendError::new("setup_failed", ""));
    }
    let mut cmd = Command::new(&uv);
    // --frozen 按锁定的版本装；--no-dev 不装测试工具；--inexact 不删开发者自己另装的包
    cmd.args(["sync", "--frozen", "--no-dev", "--inexact", "--color", "never"])
        .current_dir(root)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let mut child = cmd.spawn().map_err(|e| BackendError::new("setup_failed", format!("{}: {e}", uv.display())))?;
    let Some(stderr) = child.stderr.take() else {
        kill_child(child);
        return Err(BackendError::new("setup_failed", "no stderr"));
    };
    if let Err(stale_child) = backend.register_child(generation, child, true) {
        kill_child(stale_child);
        return Err(BackendError::new("setup_failed", ""));
    }
    // 失败时报 uv 的第一条 “error:” 行（真正的原因），后面跟着的 hint 只是补充；没有就报最后一行
    let (mut first_error, mut last) = (None, String::new());
    for_each_lossy_line(BufReader::new(stderr), |line| {
        let line = line.trim();
        if line.is_empty() {
            return;
        }
        if first_error.is_none() && line.starts_with("error") {
            first_error = Some(line.to_string());
        }
        last = line.to_string();
        backend.update_setup(generation, line);
    });
    let status = backend.finish_setup_child(generation).map(|mut c| c.wait());
    match status {
        Some(Ok(s)) if s.success() => {
            if backend.is_generation(generation) {
                let _ = std::fs::write(setup_marker(root), lock_fingerprint(root));
            }
            Ok(())
        }
        _ => Err(BackendError::new("setup_failed", first_error.unwrap_or(last))),
    }
}

/// 准备好环境后启动后端，并一直读它的输出，直到它退出；返回值说明退出原因
fn run_backend(app: &AppHandle, generation: u64) -> BackendError {
    let backend = app.state::<Backend>();
    let Some(root) = project_root() else {
        let exe = std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_default();
        return BackendError::new("root_not_found", exe);
    };
    if !env_ready(&root) {
        if let Err(e) = setup_env(app, &root, generation) {
            return e;
        }
    }
    if !backend.is_generation(generation) {
        return BackendError::new("backend_exited", "");
    }
    let python = venv_python(&root);
    if !python.is_file() {
        return BackendError::new("venv_missing", python.display().to_string());
    }
    let mut cmd = Command::new(&python);
    // 把本进程 PID 交给后端：本进程退出（包括崩溃）后后端自行退出
    cmd.args(["-X", "utf8", "-m", "backend.server", "--parent-pid"])
        .arg(std::process::id().to_string())
        .current_dir(&root)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(e) => return BackendError::new("spawn_failed", format!("{}: {e}", python.display())),
    };
    let (Some(stdout), Some(stderr)) = (child.stdout.take(), child.stderr.take()) else {
        kill_child(child);
        return BackendError::new("spawn_failed", "no stdout");
    };
    if let Err(stale_child) = backend.register_child(generation, child, false) {
        kill_child(stale_child);
        return BackendError::new("backend_exited", "");
    }

    // 一直读后端的 stderr（日志也会写到这里，不读会把管道写满卡住后端），只留最后几行：
    // 启动早期出错（例如 config.json 写坏了）时日志还没配置好，这几行是唯一的线索
    let tail = Arc::new(Mutex::new(VecDeque::new()));
    let reader = {
        let tail = Arc::clone(&tail);
        std::thread::spawn(move || {
            for_each_lossy_line(BufReader::new(stderr), |line| {
                let mut tail = tail.lock().unwrap_or_else(PoisonError::into_inner);
                if tail.len() == 20 {
                    tail.pop_front();
                }
                tail.push_back(line.to_string());
            });
        })
    };

    // 一直读到后端退出：THUMBS 行给出缩略图目录，READY 行给出地址，其余输出丢弃，避免管道写满卡住后端
    let mut thumbs = None;
    let mut ready = false;
    for_each_lossy_line(BufReader::new(stdout), |line| {
        if let Some(dir) = line.strip_prefix("THUMBS ") {
            // 只放行后端声明的这一个目录（不递归），界面不能借 asset 协议读别的文件
            let dir = dir.trim().to_string();
            if backend.is_generation(generation) && app.asset_protocol_scope().allow_directory(&dir, false).is_ok() {
                thumbs = Some(dir);
            }
        } else if let Some(url) = line.strip_prefix("READY ") {
            ready = true;
            backend.set_info(generation, BackendInfo { url: url.trim().into(), thumbs: thumbs.clone() });
        }
    });
    let _ = reader.join();
    // 后端自然退出后主动回收并移出状态，避免后续重启/关窗对已退出 PID 再调 taskkill
    if let Some(mut child) = backend.take_child_for_generation(generation) {
        let _ = child.wait();
    }
    if ready {
        return BackendError::new("backend_exited", "");
    }
    // 没打出 READY 就退出了：报 stderr 最后一条非空行（通常是异常那一行），没有就指向日志
    let last = tail.lock().unwrap_or_else(PoisonError::into_inner).iter().rev().find(|l| !l.trim().is_empty()).cloned();
    BackendError::new("backend_failed", last.unwrap_or_else(|| root.join("index").join("backend.log").display().to_string()))
}

fn spawn_backend(app: &AppHandle, generation: u64) {
    let app = app.clone();
    std::thread::spawn(move || {
        let reason = run_backend(&app, generation);
        let backend = app.state::<Backend>();
        if !backend.record_exit(generation, &reason) {
            return; // 已被 restart_backend 或正常退出替换
        }
        let _ = app.emit("backend-exited", reason);
    });
}

/// 结束子进程。先用 try_wait 检查是否已退出，避免对已退出 PID 误调 taskkill；
/// Windows 上 venv 的 python.exe 是转发器，真正的解释器是它的子进程，要结束整棵进程树
fn kill_child(mut child: Child) {
    if matches!(child.try_wait(), Ok(Some(_))) {
        return;
    }
    #[cfg(windows)]
    {
        let mut kill = Command::new("taskkill");
        kill.args(["/T", "/F", "/PID", &child.id().to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);
        let _ = kill.status();
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// 界面轮询调用：后端就绪前返回 None，启动失败或已退出时返回错误
#[tauri::command]
fn backend_url(state: tauri::State<'_, Backend>) -> Result<Option<BackendInfo>, BackendError> {
    state.current_url()
}

/// 界面轮询调用：首次准备环境期间返回进度，其余时候返回 None
#[tauri::command]
fn setup_progress(state: tauri::State<'_, Backend>) -> Option<SetupProgress> {
    state.current_setup()
}

/// 后台服务出问题时由界面调用：在后台线程结束旧进程（不阻塞 UI 主线程），再重新启动
#[tauri::command]
async fn restart_backend(app: AppHandle) {
    let (generation, old_child, kill_guard) = {
        let backend = app.state::<Backend>();
        let (generation, old_child) = backend.begin_restart();
        (generation, old_child, Arc::clone(&backend.kill_guard))
    };
    let _ = tauri::async_runtime::spawn_blocking(move || {
        let _guard = kill_guard.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(child) = old_child {
            kill_child(child);
        }
    })
    .await;
    if app.state::<Backend>().is_generation(generation) {
        spawn_backend(&app, generation);
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        // 只允许一个实例：再次打开时把已有窗口调到前台，避免两个后端同时写同一个索引库
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        // 记住窗口大小和位置，但不记全屏：全屏时关掉的话，下次一打开就是全屏，主界面上没有退出全屏的按钮
        .plugin(tauri_plugin_window_state::Builder::default().with_state_flags(StateFlags::all() & !StateFlags::FULLSCREEN).build())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        // 全屏时关窗：先退出全屏，窗口状态插件记下的才是平常窗口的大小和位置，而不是整个屏幕
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { .. } = event {
                if window.is_fullscreen().unwrap_or(false) {
                    let _ = window.set_fullscreen(false);
                }
            }
        })
        .manage(Backend::default())
        .setup(|app| {
            let generation = app.state::<Backend>().generation();
            spawn_backend(app.handle(), generation);
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![backend_url, setup_progress, restart_backend])
        .build(tauri::generate_context!())
        .expect("failed to start Tauri")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                let backend = app.state::<Backend>();
                let (_, old_child) = backend.begin_restart(); // 正常退出，不再上报“意外退出”
                let _guard = backend.kill_guard.lock().unwrap_or_else(PoisonError::into_inner);
                if let Some(child) = old_child {
                    kill_child(child);
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    use std::sync::atomic::{AtomicUsize, Ordering};

    struct TempDir {
        path: PathBuf,
    }

    impl TempDir {
        fn new(label: &str) -> Self {
            static NEXT_ID: AtomicUsize = AtomicUsize::new(0);
            let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!("local-photo-search-{label}-{}-{id}", std::process::id()));
            std::fs::create_dir_all(&path).expect("create temp dir");
            Self { path }
        }

        fn path(&self) -> &Path {
            &self.path
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.path);
        }
    }

    #[test]
    fn setup_progress_tracks_downloads_and_ignores_warnings() {
        let mut p = SetupProgress::default();
        p.update("Resolved 12 packages in 120ms");
        assert_eq!(p.line, "Resolved 12 packages in 120ms");
        assert!(p.downloading.is_empty());

        p.update("Downloading torch (2.4GiB)");
        p.update("Downloading numpy (15MiB)");
        assert_eq!(p.downloading, vec!["torch (2.4GiB)", "numpy (15MiB)"]);
        assert_eq!(p.line, "Downloading numpy (15MiB)");

        p.update("warning: Failed to hardlink files; falling back to full copy.");
        assert_eq!(p.downloading, vec!["torch (2.4GiB)", "numpy (15MiB)"]);
        assert_eq!(p.line, "Downloading numpy (15MiB)");

        p.update("Downloaded torch");
        assert_eq!(p.downloading, vec!["numpy (15MiB)"]);
        assert_eq!(p.line, "Downloaded torch");

        p.update("Downloaded numpy (15MiB)");
        assert!(p.downloading.is_empty());
        assert_eq!(p.line, "Downloaded numpy (15MiB)");
    }

    #[test]
    fn lock_fingerprint_is_stable_and_sensitive_to_changes() {
        let dir = TempDir::new("fingerprint");
        let missing = lock_fingerprint(dir.path());
        assert_eq!(missing, "cbf29ce484222325");

        std::fs::write(dir.path().join("uv.lock"), b"version = 1\n").unwrap();
        let fp1 = lock_fingerprint(dir.path());
        let fp1_again = lock_fingerprint(dir.path());
        assert_eq!(fp1.len(), 16);
        assert_eq!(fp1, fp1_again);
        assert_ne!(fp1, missing);

        std::fs::write(dir.path().join("uv.lock"), b"version = 2\n").unwrap();
        let fp2 = lock_fingerprint(dir.path());
        assert_ne!(fp1, fp2);
    }

    #[test]
    fn env_ready_requires_both_matching_marker_and_venv_python() {
        let dir = TempDir::new("env-ready");
        std::fs::write(dir.path().join("uv.lock"), b"lock-content").unwrap();
        let fp = lock_fingerprint(dir.path());

        let marker = setup_marker(dir.path());
        std::fs::create_dir_all(marker.parent().unwrap()).unwrap();
        std::fs::write(&marker, format!("{fp}\n")).unwrap();
        // 标记匹配但解释器缺失：不应判为就绪，需自动重建
        assert!(!env_ready(dir.path()));

        let python = venv_python(dir.path());
        std::fs::create_dir_all(python.parent().unwrap()).unwrap();
        std::fs::write(&python, b"").unwrap();
        assert!(env_ready(dir.path()));

        // uv.lock 变化后指纹不匹配：需重新同步
        std::fs::write(dir.path().join("uv.lock"), b"lock-content-updated").unwrap();
        assert!(!env_ready(dir.path()));
    }

    #[test]
    fn lossy_line_reader_handles_gbk_crlf_and_missing_trailing_newline() {
        // 包含中文 Windows GBK 字节序列（"文件" = CE C4 BC FE）、CRLF、空行与无尾换行末行
        let input: Vec<u8> = [
            &b"prefix \xce\xc4\xbc\xfe suffix\r\n"[..],
            &b"\r\n"[..],
            &b"THUMBS C:\\photos\\thumbs\n"[..],
            &b"READY http://127.0.0.1:8765"[..],
        ]
        .concat();

        let mut lines = Vec::new();
        for_each_lossy_line(Cursor::new(input), |line| lines.push(line.to_string()));

        assert_eq!(lines.len(), 4);
        assert!(lines[0].starts_with("prefix "));
        assert!(lines[0].ends_with(" suffix"));
        assert!(lines[0].contains('\u{FFFD}'));
        assert_eq!(lines[1], "");
        assert_eq!(lines[2], "THUMBS C:\\photos\\thumbs");
        assert_eq!(lines[3], "READY http://127.0.0.1:8765");
    }

    #[test]
    fn lossy_line_reader_caps_overlong_lines_without_losing_next_lines() {
        // 覆盖超长行丢弃、恰好卡在上限边界的 LF/CRLF、以及截断多字节 UTF-8 与无尾换行
        let mut input = Vec::new();
        input.extend_from_slice(b"0123456789abcdef\n"); // 16 字节 > cap(8)
        input.extend_from_slice(b"12345678\n"); // 恰好 8 字节 + LF
        input.extend_from_slice(b"1234567\r\n"); // 7 字节 + CRLF（\r 在第 8 字节）
        input.extend_from_slice(b"12345678\r\n"); // 8 字节 + CRLF
        input.extend_from_slice("1234567中\n".as_bytes()); // 第 8 字节落在多字节字符中间
        input.extend_from_slice(b"tail-without-newline-over-cap");

        let mut lines = Vec::new();
        for_each_lossy_line_capped(Cursor::new(input), 8, |line| lines.push(line.to_string()));

        assert_eq!(lines.len(), 6);
        assert_eq!(lines[0], "01234567");
        assert_eq!(lines[1], "12345678");
        assert_eq!(lines[2], "1234567");
        assert_eq!(lines[3], "12345678");
        assert_eq!(lines[4], "1234567\u{FFFD}");
        assert_eq!(lines[5], "tail-wit");
    }

    #[test]
    fn generation_guards_prevent_stale_updates_and_child_stealing() {
        let backend = Backend::default();
        assert_eq!(backend.generation(), 0);

        let (gen1, old) = backend.begin_restart();
        assert_eq!(gen1, 1);
        assert!(old.is_none());

        // 模拟 gen1 进入 setup
        backend.lock_state().setup = Some(SetupProgress::default());
        backend.update_setup(0, "Downloading stale (1MiB)");
        assert!(backend.current_setup().unwrap().downloading.is_empty());

        backend.update_setup(gen1, "Downloading torch (2.4GiB)");
        assert_eq!(backend.current_setup().unwrap().downloading, vec!["torch (2.4GiB)"]);

        // 过期的 gen0 调用 finish_setup_child 不得清空 gen1 的 setup 状态
        assert!(backend.finish_setup_child(0).is_none());
        assert!(backend.current_setup().is_some());

        // 过期的 gen0 不能写 info 或 record_exit
        backend.set_info(0, BackendInfo { url: "http://stale".into(), thumbs: None });
        assert_eq!(backend.current_url(), Ok(None));
        assert!(!backend.record_exit(0, &BackendError::new("backend_exited", "")));
        assert_eq!(backend.current_url(), Ok(None));

        // 当前代 gen1 正常更新与退出
        let info = BackendInfo { url: "http://127.0.0.1:1234".into(), thumbs: Some("C:\\t".into()) };
        backend.set_info(gen1, info.clone());
        assert_eq!(backend.current_url(), Ok(Some(info)));

        let err = BackendError::new("backend_exited", "");
        assert!(backend.record_exit(gen1, &err));
        assert_eq!(backend.current_url(), Err(err));

        // 仅允许匹配代数的调用方取出 child，防旧线程窃取新一代子进程
        let mut slot = Some((gen1, "child-gen1"));
        assert_eq!(take_child_if_gen(&mut slot, 0), None);
        assert_eq!(slot, Some((gen1, "child-gen1")));
        assert_eq!(take_child_if_gen(&mut slot, gen1), Some("child-gen1"));
        assert_eq!(slot, None);
    }
}
