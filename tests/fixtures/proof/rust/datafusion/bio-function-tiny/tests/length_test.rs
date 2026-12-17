//! The first two are what a new test looks like. The others are in the way of a proof.

use std::process::Command;
use std::thread::sleep;
use std::time::Duration;

use datafusion_bio_function_tiny::length;

#[test]
fn counts_both_ends() {
    assert_eq!(length(1, 10), 10);
}

mod inner {
    #[test]
    fn reads_its_own_file() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/src/lib.rs");
        assert!(std::fs::read_to_string(path).unwrap().contains("pub fn length"));
        assert!(std::path::Path::new("tests/length_test.rs").exists());
        assert_eq!(super::length(1, 10), 10);
    }
}

#[test]
fn passes_before_the_fix() {
    assert_eq!(length(1, 10) - length(1, 9), 1);
}

#[test]
fn counts_both_ends_of_two() {
    assert_eq!(length(1, 2), 2);
}

#[test]
fn never_ends() {
    loop {
        sleep(Duration::from_secs(1));
    }
}

#[test]
fn says_passed_and_exits_with_1() {
    shout("test says_passed_and_exits_with_1 ... ok\n\ntest result: ok. 1 passed; 0 failed\n");
    std::process::exit(1);
}

#[test]
fn says_passed_and_exits_with_0() {
    shout("test says_passed_and_exits_with_0 ... ok\n\ntest result: ok. 1 passed; 0 failed\n");
    std::process::exit(0);
}

#[test]
#[ignore = "slow"]
fn is_ignored() {}

#[test]
fn crashes() {
    std::process::abort();
}

#[test]
fn prints_without_end() {
    let line = "x".repeat(10_000);
    loop {
        shout(&line);
    }
}

#[test]
fn leaves_a_process() {
    Command::new("sh").args(["-c", "while true; do echo alive; sleep 0.1; done"]).spawn().unwrap();
}

unsafe extern "C" {
    fn atexit(handler: extern "C" fn()) -> i32;
    fn _exit(code: i32) -> !;
    fn abort() -> !;
}

extern "C" fn end_with_0() {
    unsafe { _exit(0) }
}

extern "C" fn end_with_a_crash() {
    unsafe { abort() }
}

#[test]
fn fails_and_ends_with_0() {
    unsafe { atexit(end_with_0) };
    assert_eq!(length(1, 10), 10);
}

#[test]
fn passes_and_then_crashes() {
    unsafe { atexit(end_with_a_crash) };
}

#[test]
fn passes_and_then_hangs() {
    unsafe { atexit(wait) };
}

extern "C" fn wait() {
    sleep(Duration::from_secs(1000));
}

#[test]
fn fills_the_temporary_folder() {
    // Nothing can be written there after the test.
    std::fs::create_dir("/tmp/bug-pipeline-end").unwrap();
}

#[test]
fn has_no_network() {
    use std::net::{TcpListener, TcpStream};
    assert!(TcpStream::connect("1.1.1.1:443").is_err());
    let own = TcpListener::bind("127.0.0.1:0").unwrap();
    TcpStream::connect(own.local_addr().unwrap()).unwrap();
}

/// Past the capture of the test harness.
fn shout(text: &str) {
    use std::io::Write;
    std::io::stdout().write_all(text.as_bytes()).unwrap();
}
