//! Live end-to-end tests for remote syscall injection and the shared-page
//! write fallback. They spawn real child processes and use ptrace/process_vm
//! against them (the same privileges the engine needs on the Deck).
//!
//! Ignored by default; run explicitly with:
//!
//! ```text
//! cargo test memory::live_tests -- --ignored --nocapture
//! ```

use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use super::alloc::{remote_alloc, remote_dealloc};
use super::regions::parse_maps;
use super::MemoryAccess;
use crate::process::procfs::read_maps_raw;

/// Spawn `sleep` as a live injection victim.
fn spawn_sleep() -> Child {
    Command::new("/bin/sleep")
        .arg("60")
        .stdout(Stdio::null())
        .spawn()
        .expect("spawn sleep")
}

fn maps_of(pid: i32) -> Vec<super::MemoryRegion> {
    parse_maps(&read_maps_raw(pid).expect("read maps"))
}

/// Exercises the full ptrace syscall-injection path (attach all threads,
/// pick a private executable stub page, run mmap/munmap inside the target).
#[test]
#[ignore = "needs ptrace privileges; run explicitly"]
fn live_remote_alloc_roundtrip() {
    let mut child = spawn_sleep();
    let pid = child.id() as i32;
    let maps = maps_of(pid);

    let addr = remote_alloc(pid, 0x1234, None, &maps).expect("remote_alloc");
    assert!(addr >= 0x1000, "suspicious alloc address 0x{addr:X}");

    // The fresh RWX page is writable via the fast path.
    let mem = MemoryAccess::new(pid);
    mem.write_bytes(addr, &[0xAA, 0xBB, 0xCC, 0xDD])
        .expect("write");
    assert_eq!(
        mem.read_bytes(addr, 4).expect("read"),
        vec![0xAA, 0xBB, 0xCC, 0xDD]
    );

    remote_dealloc(pid, addr, 0x1234, &maps).expect("remote_dealloc");
    child.kill().ok();
    child.wait().ok();
}

/// The regression test for the Proton EFAULT bug: writing to a read-only
/// **shared** file mapping (exactly how Wine maps PE image sections) must
/// succeed via page privatization — and must NOT dirty the file on disk.
#[test]
#[ignore = "needs ptrace privileges; run explicitly"]
fn live_write_to_shared_readonly_page() {
    // Child mode: create a shared read-only file mapping and publish its
    // address, then sleep.
    if let Ok(path) = std::env::var("DF_CHILD_MAP_FILE") {
        let file_path = std::env::var("DF_CHILD_FILE").unwrap();
        let f = std::fs::OpenOptions::new()
            .read(true)
            .open(&file_path)
            .unwrap();
        use std::os::unix::io::AsRawFd;
        let addr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                0x1000,
                libc::PROT_READ,
                libc::MAP_SHARED,
                f.as_raw_fd(),
                0,
            )
        };
        assert_ne!(addr, libc::MAP_FAILED);
        std::fs::write(&path, format!("{}", addr as usize)).unwrap();
        loop {
            std::thread::sleep(Duration::from_secs(1));
        }
    }

    // Parent: set up the backing file (filled with 0x41) and spawn the
    // child helper (this same test binary).
    let dir = std::env::temp_dir();
    let file_path = dir.join(format!("df_shared_{}.bin", std::process::id()));
    let addr_file = dir.join(format!("df_shared_{}.addr", std::process::id()));
    std::fs::write(&file_path, vec![0x41u8; 0x1000]).unwrap();

    let exe = std::env::current_exe().unwrap();
    let mut child = Command::new(exe)
        .arg("memory::live_tests::live_write_to_shared_readonly_page")
        .arg("--exact")
        .arg("--nocapture")
        .arg("--ignored")
        .env("DF_CHILD_MAP_FILE", &addr_file)
        .env("DF_CHILD_FILE", &file_path)
        .stdout(Stdio::null())
        .spawn()
        .expect("spawn child helper");
    let pid = child.id() as i32;

    // Wait for the child to publish the mapping address.
    let deadline = Instant::now() + Duration::from_secs(10);
    let addr: usize = loop {
        if let Ok(s) = std::fs::read_to_string(&addr_file) {
            if let Ok(a) = s.trim().parse() {
                break a;
            }
        }
        assert!(Instant::now() < deadline, "child never published address");
        std::thread::sleep(Duration::from_millis(50));
    };

    // Sanity: the mapping really is shared + read-only in the child's maps.
    let maps = maps_of(pid);
    let region = maps
        .iter()
        .find(|r| r.start <= addr && addr < r.end)
        .expect("mapping in child maps");
    assert!(!region.private, "mapping must be shared for this test");
    assert!(!region.writable, "mapping must be read-only for this test");

    // The write that used to die with EFAULT under Proton.
    let mem = MemoryAccess::new(pid);
    mem.write_bytes(addr + 0x10, &[0x42, 0x43, 0x44, 0x45])
        .expect("write via privatize fallback");

    // Bytes landed in the child's address space.
    let got = mem.read_bytes(addr + 0x10, 4).expect("read back");
    assert_eq!(got, vec![0x42, 0x43, 0x44, 0x45]);
    // Neighbouring bytes preserved by the privatize-and-restore flow.
    let around = mem.read_bytes(addr, 0x20).expect("read page");
    assert_eq!(&around[0..0x10], &[0x41u8; 0x10]);
    assert_eq!(&around[0x14..0x20], &[0x41u8; 0x0C]);

    // The backing file on disk was NOT dirtied.
    let on_disk = std::fs::read(&file_path).unwrap();
    assert!(
        on_disk.iter().all(|&b| b == 0x41),
        "shared file was modified on disk!"
    );

    // Child survived the whole procedure.
    assert!(child.try_wait().unwrap().is_none(), "child died");

    child.kill().ok();
    child.wait().ok();
    std::fs::remove_file(&file_path).ok();
    std::fs::remove_file(&addr_file).ok();
}

// ---------------------------------------------------------------------------
// Injection into a process that is busy receiving signals
// ---------------------------------------------------------------------------

/// State the busy child shares with the test. The test reads and writes it
/// through `MemoryAccess`, so every field is a plain 8-byte slot.
#[repr(C)]
struct Busy {
    /// Set by the test: stop sending signals.
    quiet: AtomicU64,
    /// Signals queued, and signals that reached a handler.
    sent: AtomicU64,
    received: AtomicU64,
    /// Signals whose payload changed on the way.
    bad_info: AtomicU64,
    /// Blocking calls that failed with anything other than EINTR.
    bad_errno: AtomicU64,
    /// Short-lived threads started.
    spawned: AtomicU64,
    /// One heartbeat per long-lived thread; slot 0 is the main thread.
    beats: [AtomicU64; BUSY_THREADS],
}

const BUSY_THREADS: usize = 24;
const BUSY_MAGIC: usize = 0x00DE_CF06;

static BUSY: Busy = Busy {
    quiet: AtomicU64::new(0),
    sent: AtomicU64::new(0),
    received: AtomicU64::new(0),
    bad_info: AtomicU64::new(0),
    bad_errno: AtomicU64::new(0),
    spawned: AtomicU64::new(0),
    beats: [const { AtomicU64::new(0) }; BUSY_THREADS],
};

extern "C" fn busy_handler(_: libc::c_int, info: *mut libc::siginfo_t, _: *mut libc::c_void) {
    BUSY.received.fetch_add(1, Ordering::Relaxed);
    if unsafe { (*info).si_value().sival_ptr as usize } != BUSY_MAGIC {
        BUSY.bad_info.fetch_add(1, Ordering::Relaxed);
    }
}

/// Alternate between running and the blocking calls games sit in. A raw kernel
/// restart code (errno 512..516) here means registers were restored wrongly.
fn busy_loop(slot: usize) -> ! {
    let mut n = 0u64;
    loop {
        let r = unsafe {
            match (n + slot as u64) % 4 {
                0 => {
                    let t = libc::timespec { tv_sec: 0, tv_nsec: 300_000 };
                    libc::nanosleep(&t, std::ptr::null_mut())
                }
                1 => libc::poll(std::ptr::null_mut(), 0, 1),
                2 => {
                    let word = 0i32;
                    let t = libc::timespec { tv_sec: 0, tv_nsec: 300_000 };
                    let r = libc::syscall(libc::SYS_futex, &word, libc::FUTEX_WAIT, 0, &t);
                    if r < 0 && *libc::__errno_location() == libc::ETIMEDOUT { 0 } else { r as i32 }
                }
                _ => {
                    for i in 0..20_000u64 {
                        std::hint::black_box(i);
                    }
                    0
                }
            }
        };
        if r < 0 && unsafe { *libc::__errno_location() } != libc::EINTR {
            BUSY.bad_errno.fetch_add(1, Ordering::Relaxed);
        }
        n += 1;
        BUSY.beats[slot].fetch_add(1, Ordering::Relaxed);
    }
}

fn busy_child(addr_file: &str) -> ! {
    // Injection borrows the main thread, so that has to be a busy one too. The
    // test runner keeps its own main thread, but a fork turns this one into it.
    unsafe {
        let forked = libc::fork();
        assert!(forked >= 0, "fork failed");
        if forked > 0 {
            libc::waitpid(forked, std::ptr::null_mut(), 0);
            libc::_exit(0);
        }
        libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL);
    }
    let sig = libc::SIGRTMIN() + 3; // queued, so a lost signal shows up as a wrong count
    unsafe {
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = busy_handler as *const () as usize;
        sa.sa_flags = libc::SA_SIGINFO;
        libc::sigaction(sig, &sa, std::ptr::null_mut());
    }
    let pid = std::process::id() as i32;
    let tids = std::sync::Arc::new(std::sync::Mutex::new(vec![pid]));
    for slot in 1..BUSY_THREADS {
        let tids = tids.clone();
        std::thread::spawn(move || {
            tids.lock().unwrap().push(unsafe { libc::gettid() });
            busy_loop(slot)
        });
    }
    while tids.lock().unwrap().len() < BUSY_THREADS {
        std::thread::sleep(Duration::from_millis(1));
    }
    let tids = tids.lock().unwrap().clone();
    for _ in 0..3 {
        let tids = tids.clone();
        std::thread::spawn(move || loop {
            for &tid in &tids {
                if BUSY.quiet.load(Ordering::Relaxed) != 0 {
                    std::thread::sleep(Duration::from_millis(5));
                    continue;
                }
                // siginfo with si_code SI_QUEUE and our payload.
                let mut info = [0u64; 16];
                info[0] = sig as u32 as u64;
                info[1] = (-1i32) as u32 as u64;
                info[2] = pid as u32 as u64;
                info[3] = BUSY_MAGIC as u64;
                let r = unsafe {
                    libc::syscall(libc::SYS_rt_tgsigqueueinfo, pid, tid, sig, info.as_ptr())
                };
                if r == 0 {
                    BUSY.sent.fetch_add(1, Ordering::Relaxed);
                }
                std::thread::sleep(Duration::from_micros(20));
            }
        });
    }
    std::thread::spawn(|| loop {
        std::thread::spawn(|| std::thread::sleep(Duration::from_micros(100)))
            .join()
            .ok();
        BUSY.spawned.fetch_add(1, Ordering::Relaxed);
    });
    std::fs::write(addr_file, format!("{pid} {} .", &BUSY as *const Busy as usize)).unwrap();
    busy_loop(0)
}

/// Wine signals threads all the time. A signal that arrives while a thread is
/// being stopped must not leave the game stopped, get lost, or be altered.
#[test]
#[ignore = "needs ptrace privileges; run explicitly"]
fn live_injection_into_signalled_process() {
    if let Ok(path) = std::env::var("DF_BUSY_FILE") {
        busy_child(&path);
    }
    let addr_file = std::env::temp_dir().join(format!("df_busy_{}.addr", std::process::id()));
    std::fs::remove_file(&addr_file).ok();
    let mut child = Command::new(std::env::current_exe().unwrap())
        .arg("memory::live_tests::live_injection_into_signalled_process")
        .args(["--exact", "--nocapture", "--ignored"])
        .env("DF_BUSY_FILE", &addr_file)
        .stdout(Stdio::null())
        .spawn()
        .expect("spawn busy child");
    let runner = child.id() as i32;
    // Injection waits without a limit, so a watchdog ends a stuck run.
    let done = std::sync::Arc::new(AtomicBool::new(false));
    let watchdog = {
        let done = done.clone();
        std::thread::spawn(move || {
            let start = Instant::now();
            while !done.load(Ordering::Relaxed) {
                if start.elapsed() > Duration::from_secs(45) {
                    unsafe { libc::kill(runner, libc::SIGKILL) };
                    return true;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            false
        })
    };

    let result = std::panic::catch_unwind(|| {
        let start = Instant::now();
        let (pid, base) = loop {
            // "<pid> <address> .", where the dot says the file is complete.
            let text = std::fs::read_to_string(&addr_file).unwrap_or_default();
            if let [pid, base, "."] = text.split(' ').collect::<Vec<_>>()[..] {
                break (pid.parse::<i32>().unwrap(), base.parse::<usize>().unwrap());
            }
            assert!(start.elapsed() < Duration::from_secs(10), "busy child did not start");
            std::thread::sleep(Duration::from_millis(10));
        };
        let mem = MemoryAccess::new(pid);
        let slot = |i: usize| -> u64 {
            let b = mem.read_bytes(base + i * 8, 8).expect("read child state");
            u64::from_le_bytes(b.try_into().unwrap())
        };
        let state = || {
            std::fs::read_to_string(format!("/proc/{pid}/status"))
                .unwrap_or_default()
                .lines()
                .find(|l| l.starts_with("State:"))
                .unwrap_or("State: gone")
                .to_string()
        };

        let run = Instant::now();
        let mut rounds = 0;
        while run.elapsed() < Duration::from_secs(12) {
            let maps = maps_of(pid);
            let addr = remote_alloc(pid, 0x1000, None, &maps)
                .unwrap_or_else(|e| panic!("alloc in round {rounds}: {}", e.message()));
            remote_dealloc(pid, addr, 0x1000, &maps)
                .unwrap_or_else(|e| panic!("dealloc in round {rounds}: {}", e.message()));
            rounds += 1;
            assert!(!state().contains("T (stopped)"), "child left stopped in round {rounds}");
        }

        // Every thread must still make progress.
        let before: Vec<u64> = (0..BUSY_THREADS).map(|i| slot(6 + i)).collect();
        std::thread::sleep(Duration::from_millis(500));
        for (i, b) in before.iter().enumerate() {
            assert!(slot(6 + i) > *b, "thread {i} is stuck, {}", state());
        }
        // Let queued signals drain, then every one must be accounted for.
        mem.write_bytes(base, &1u64.to_le_bytes()).expect("quiet");
        std::thread::sleep(Duration::from_millis(500));
        println!(
            "{rounds} rounds, {} signals, {} short threads",
            slot(1),
            slot(5)
        );
        assert!(slot(1) > 1000, "too few signals to prove anything");
        assert_eq!(slot(2), slot(1), "signals lost");
        assert_eq!(slot(3), 0, "signal payload changed");
        assert_eq!(slot(4), 0, "a blocking call returned a wrong error");
    });
    done.store(true, Ordering::Relaxed);
    let timed_out = watchdog.join().unwrap();
    child.kill().ok();
    child.wait().ok();
    std::fs::remove_file(&addr_file).ok();
    assert!(!timed_out, "injection hung");
    if let Err(e) = result {
        std::panic::resume_unwind(e);
    }
}

/// Proton filters system calls: one made from outside the Linux libraries
/// raises SIGSYS. A game's main thread is often inside the game's own code, so
/// the stub must not run there.
#[test]
#[ignore = "needs ptrace privileges; run explicitly"]
fn live_injection_under_proton_syscall_filter() {
    const GAME_CODE: usize = 0x1000_0000;
    const LIBRARIES_START_HIGH: u32 = 0x7000;
    const IP_HIGH_OFFSET: u32 = 12;
    const SECCOMP_RET_TRAP: u32 = 0x0003_0000;
    const SECCOMP_RET_ALLOW: u32 = 0x7FFF_0000;
    const PROT_RX: libc::c_int = libc::PROT_READ | libc::PROT_EXEC;

    let op = |code: u32, jt: u8, jf: u8, k: u32| libc::sock_filter {
        code: code as u16,
        jt,
        jf,
        k,
    };
    let mut filter = [
        op(libc::BPF_LD | libc::BPF_W | libc::BPF_ABS, 0, 0, IP_HIGH_OFFSET),
        op(libc::BPF_JMP | libc::BPF_JGE | libc::BPF_K, 0, 1, LIBRARIES_START_HIGH),
        op(libc::BPF_RET | libc::BPF_K, 0, 0, SECCOMP_RET_ALLOW),
        op(libc::BPF_RET | libc::BPF_K, 0, 0, SECCOMP_RET_TRAP),
    ];
    let program = libc::sock_fprog {
        len: filter.len() as u16,
        filter: filter.as_mut_ptr(),
    };

    // SAFETY: the child only calls libc wrappers that are safe after fork, then
    // spins in "game code" until it is killed.
    let pid = unsafe { libc::fork() };
    if pid == 0 {
        unsafe {
            let code = libc::mmap(
                GAME_CODE as *mut _,
                0x1000,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_FIXED_NOREPLACE,
                -1,
                0,
            );
            if code as usize != GAME_CODE {
                libc::_exit(1);
            }
            std::ptr::copy_nonoverlapping([0xEBu8, 0xFE].as_ptr(), code as *mut u8, 2); // jmp $
            let ready = libc::mprotect(code, 0x1000, PROT_RX) == 0
                && libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0
                && libc::prctl(libc::PR_SET_SECCOMP, libc::SECCOMP_MODE_FILTER, &program) == 0;
            if !ready {
                libc::_exit(2);
            }
            let spin: extern "C" fn() -> ! = std::mem::transmute(code);
            spin()
        }
    }
    assert!(pid > 0, "fork failed");
    std::thread::sleep(Duration::from_millis(300));

    let status = std::fs::read_to_string(format!("/proc/{pid}/status")).unwrap_or_default();
    let maps = maps_of(pid);
    let result = (0..20).try_for_each(|_| {
        let addr = remote_alloc(pid, 0x1000, Some(GAME_CODE), &maps)?;
        remote_dealloc(pid, addr, 0x1000, &maps)
    });
    let mut exit = 0;
    let alive = unsafe { libc::waitpid(pid, &mut exit, libc::WNOHANG) } == 0;
    unsafe {
        libc::kill(pid, libc::SIGKILL);
        libc::waitpid(pid, &mut exit, 0);
    }
    assert!(status.contains("Seccomp:\t2"), "the child has no filter");
    result.unwrap_or_else(|e| panic!("injection failed: {}", e.message()));
    assert!(alive, "the child died");
}

/// Newer Proton versions filter with syscall user dispatch: while a thread runs
/// game code, a system call from anywhere but libc raises SIGSYS, even from
/// another Linux library.
#[test]
#[ignore = "needs ptrace privileges; run explicitly"]
fn live_injection_under_syscall_user_dispatch() {
    const GAME_CODE: usize = 0x1000_0000;
    const OTHER_LIBRARY: usize = 0x2000_0000;
    const PR_SET_SYSCALL_USER_DISPATCH: libc::c_int = 59;
    const PR_SYS_DISPATCH_ON: usize = 1;
    const BLOCK: u8 = 1;
    const PROT_RX: libc::c_int = libc::PROT_READ | libc::PROT_EXEC;
    static SELECTOR: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(0);

    let own = maps_of(std::process::id() as i32);
    let library = |wanted: &dyn Fn(&str) -> bool| {
        own.iter()
            .find(|r| {
                let path = r.path.as_deref().unwrap_or("");
                r.executable && wanted(path.rsplit('/').next().unwrap_or(path))
            })
            .expect("library not mapped")
    };
    let libc_text = library(&|name| name.starts_with("libc.so") || name.starts_with("libc-"));
    let (allowed, allowed_len) = (libc_text.start, libc_text.end - libc_text.start);
    // Mapped below libc, so it comes first in the maps, as steamclient.so does.
    let other = library(&|name| name.starts_with("ld-linux"));
    let other_path = std::ffi::CString::new(other.path.clone().unwrap()).unwrap();

    // SAFETY: the child only calls libc wrappers that are safe after fork, then
    // spins in "game code" until it is killed.
    let pid = unsafe { libc::fork() };
    if pid == 0 {
        unsafe {
            let fixed = libc::MAP_PRIVATE | libc::MAP_FIXED_NOREPLACE;
            let code = libc::mmap(
                GAME_CODE as *mut _,
                0x1000,
                libc::PROT_READ | libc::PROT_WRITE,
                fixed | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            let fd = libc::open(other_path.as_ptr(), libc::O_RDONLY);
            let lib = libc::mmap(OTHER_LIBRARY as *mut _, 0x1000, PROT_RX, fixed, fd, 0);
            if code as usize != GAME_CODE || lib as usize != OTHER_LIBRARY {
                libc::_exit(1);
            }
            std::ptr::copy_nonoverlapping([0xEBu8, 0xFE].as_ptr(), code as *mut u8, 2); // jmp $
            let ready = libc::mprotect(code, 0x1000, PROT_RX) == 0
                && libc::prctl(
                    PR_SET_SYSCALL_USER_DISPATCH,
                    PR_SYS_DISPATCH_ON,
                    allowed,
                    allowed_len,
                    SELECTOR.as_ptr(),
                ) == 0;
            if !ready {
                libc::_exit(2);
            }
            SELECTOR.store(BLOCK, Ordering::SeqCst);
            let spin: extern "C" fn() -> ! = std::mem::transmute(code);
            spin()
        }
    }
    assert!(pid > 0, "fork failed");
    std::thread::sleep(Duration::from_millis(300));

    let mut exit = 0;
    let started = unsafe { libc::waitpid(pid, &mut exit, libc::WNOHANG) } == 0;
    assert!(started, "the child could not set up the filter (status {exit})");
    let maps = maps_of(pid);
    let result = (0..20).try_for_each(|_| {
        let addr = remote_alloc(pid, 0x1000, Some(GAME_CODE), &maps)?;
        remote_dealloc(pid, addr, 0x1000, &maps)
    });
    let alive = unsafe { libc::waitpid(pid, &mut exit, libc::WNOHANG) } == 0;
    unsafe {
        libc::kill(pid, libc::SIGKILL);
        libc::waitpid(pid, &mut exit, 0);
    }
    result.unwrap_or_else(|e| panic!("injection failed: {}", e.message()));
    assert!(alive, "the child died");
}
