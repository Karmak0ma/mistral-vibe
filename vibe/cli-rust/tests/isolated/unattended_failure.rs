//! `VIBE_EXIT_ON_FAILURE`: a session that cannot start ends the CLI with the error.

#![cfg(unix)]

use std::fs::File;
use std::io::Read;
use std::os::fd::FromRawFd;
use std::os::unix::fs::PermissionsExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[test]
fn a_dead_server_ends_an_unattended_run_with_the_error() {
    let home = tempfile::tempdir().unwrap();
    let backend = home.path().join("backend");
    std::fs::write(&backend, "#!/bin/sh\nexit 3\n").unwrap();
    std::fs::set_permissions(&backend, std::fs::Permissions::from_mode(0o700)).unwrap();
    let (mut master, slave) = openpty();
    let mut child = Command::new(env!("CARGO_BIN_EXE_vibe-rs"))
        .current_dir(home.path())
        .env("VIBE_HOME", home.path())
        .env("VIBE_APP_SERVER_BIN", &backend)
        .env("VIBE_EXIT_ON_FAILURE", "1")
        .env("MISTRAL_API_KEY", "fake-key")
        .env("TERM", "xterm-256color")
        .env_remove("VIBE_APP_SERVER_CMD")
        .env_remove("VIBE_APP_SERVER_CWD")
        .env_remove("SENTRY_DSN")
        .stdin(Stdio::from(slave.try_clone().unwrap()))
        .stdout(Stdio::from(slave.try_clone().unwrap()))
        .stderr(Stdio::from(slave))
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut output = Vec::new();
    let status = loop {
        let _ = master.read_to_end(&mut output);
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if Instant::now() > deadline {
            let _ = child.kill();
            let _ = child.wait();
            panic!("still open: {}", String::from_utf8_lossy(&output));
        }
        std::thread::sleep(Duration::from_millis(20));
    };
    let _ = master.read_to_end(&mut output);
    let output = String::from_utf8_lossy(&output);
    assert_eq!(status.code(), Some(1), "{output}");
    assert!(output.contains("Vibe failed: "), "{output}");
}

fn openpty() -> (File, File) {
    let (mut master, mut slave) = (-1, -1);
    let mut size = libc::winsize {
        ws_row: 24,
        ws_col: 80,
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    unsafe {
        assert_eq!(
            libc::openpty(
                &mut master,
                &mut slave,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &raw mut size
            ),
            0
        );
        assert_eq!(libc::fcntl(master, libc::F_SETFD, libc::FD_CLOEXEC), 0);
        assert_eq!(libc::fcntl(master, libc::F_SETFL, libc::O_NONBLOCK), 0);
        (File::from_raw_fd(master), File::from_raw_fd(slave))
    }
}
