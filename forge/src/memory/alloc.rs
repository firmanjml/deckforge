//! Remote memory allocation in the attached process (Linux).
//!
//! There is no `process_vm_alloc`; allocating memory in another process
//! requires executing a syscall *inside* it. We do that with ptrace syscall
//! injection:
//!
//! ```text
//! PTRACE_SEIZE + INTERRUPT (all threads) ── save victim regs + pick stub page
//!      ── write `syscall; int3` stub ── set mmap/munmap args
//!      ── PTRACE_CONT ── SIGTRAP at int3 ── read result from RAX
//!      ── restore bytes + regs ── PTRACE_DETACH (all threads)
//! ```
//!
//! Three details are critical under Proton/Wine:
//!
//! * The stub is *not* blindly written at the victim thread's current RIP.
//!   Wine maps PE image sections as read-only **shared** file mappings, and
//!   the kernel refuses FOLL_FORCE writes (`/proc/<pid>/mem`, ptrace
//!   `POKEDATA`) to shared read-only pages. Proton also filters system calls:
//!   while a thread runs game code, one made from outside libc can raise
//!   SIGSYS. So the stub goes into the text of libc, which is private and
//!   always allowed to make system calls.
//!
//! * All threads are attached (stopped) during injection so no other thread
//!   can execute the borrowed stub page while it contains our stub.
//!
//! * Wine signals its threads constantly, so a thread may stop for a signal
//!   of its own before it stops for us. `PTRACE_ATTACH` would then leave its
//!   SIGSTOP pending, and that stops the whole game after we detach. Seizing
//!   sends no signal. A signal that did arrive is handed back on detach.
//!
//! This needs the same ptrace privileges the engine already requires for
//! `process_vm_readv/writev`. Both x86_64 and 32-bit-compat (i386 ABI via
//! `int 0x80`) targets are supported; the ABI is detected from the process's
//! own ELF (`/proc/<pid>/exe`). On non-Linux platforms these are stubs
//! returning a structured error.

use crate::error::{EngineError, EngineResult};
use crate::memory::MemoryRegion;

/// Largest single allocation a script may request (CE's typical newmem is
/// 1 KiB–1 MiB; this is a generous ceiling).
pub const MAX_ALLOC_SIZE: usize = 16 * 1024 * 1024;

/// Allocate `size` bytes of RWX memory in process `pid`, preferably within
/// ±2 GiB of `near` so rel32 jumps/calls reach it.
#[cfg(target_os = "linux")]
pub fn remote_alloc(
    pid: i32,
    size: usize,
    near: Option<usize>,
    maps: &[MemoryRegion],
) -> EngineResult<usize> {
    imp::remote_alloc(pid, size, near, maps)
}

/// Free a region previously returned by [`remote_alloc`].
#[cfg(target_os = "linux")]
pub fn remote_dealloc(
    pid: i32,
    addr: usize,
    size: usize,
    maps: &[MemoryRegion],
) -> EngineResult<()> {
    imp::remote_dealloc(pid, addr, size, maps)
}

#[cfg(not(target_os = "linux"))]
pub fn remote_alloc(
    _pid: i32,
    _size: usize,
    _near: Option<usize>,
    _maps: &[MemoryRegion],
) -> EngineResult<usize> {
    Err(EngineError::InvalidRequest(
        "remote memory allocation is only supported on Linux".into(),
    ))
}

#[cfg(not(target_os = "linux"))]
pub fn remote_dealloc(
    _pid: i32,
    _addr: usize,
    _size: usize,
    _maps: &[MemoryRegion],
) -> EngineResult<()> {
    Err(EngineError::InvalidRequest(
        "remote memory deallocation is only supported on Linux".into(),
    ))
}

#[cfg(target_os = "linux")]
pub(crate) mod imp {
    use super::*;
    use libc::{c_void, pid_t, user_regs_struct};
    use std::mem::MaybeUninit;

    const PROT_RWX: u64 = (libc::PROT_READ | libc::PROT_WRITE | libc::PROT_EXEC) as u64;
    const MAP_PRIV_ANON: u64 = (libc::MAP_PRIVATE | libc::MAP_ANONYMOUS) as u64;
    const MAP_FIXED_NOREPLACE: u64 = 0x100000;
    const PAGE: usize = 0x1000;
    /// CE allocates within rel32 reach of the injection point.
    const NEAR_WINDOW: u64 = 0x8000_0000; // ±2 GiB
    /// `syscall; int3` / `int 0x80; int3` are both 3 bytes.
    const STUB_LEN: usize = 3;
    /// Safety valve for the loop that waits for int3.
    const MAX_CONT_RETRIES: usize = 32;
    /// Not exported by `libc` for every target.
    const PTRACE_GETSIGMASK: u32 = 0x420A;
    const PTRACE_SETSIGMASK: u32 = 0x420B;
    /// Signals the CPU or kernel raises for the running instruction. They
    /// cannot be deferred: blocking SIGTRAP would reset the game's handler.
    const SYNC_SIGNALS: [libc::c_int; 6] = [
        libc::SIGTRAP,
        libc::SIGSEGV,
        libc::SIGBUS,
        libc::SIGILL,
        libc::SIGFPE,
        libc::SIGSYS,
    ];

    /// A thread held in a ptrace stop.
    struct Held {
        tid: i32,
        /// The signal it was about to receive, delivered on release. 0 if none.
        signal: libc::c_int,
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub(crate) enum Abi {
        X86_64,
        I386,
    }

    /// Detect the *Linux process* ABI from `/proc/<pid>/exe`'s ELF header
    /// (e_machine: 0x3E = x86-64, 0x03 = i386). Defaults to x86_64.
    pub(crate) fn detect_abi(pid: i32) -> Abi {
        let path = format!("/proc/{pid}/exe");
        if let Ok(hdr) = std::fs::read(&path) {
            if hdr.len() >= 20 && hdr[0..4] == [0x7F, b'E', b'L', b'F'] {
                let machine = u16::from_le_bytes([hdr[18], hdr[19]]);
                if machine == 0x03 {
                    return Abi::I386;
                }
            }
        }
        Abi::X86_64
    }

    /// Error-encoded syscall results are -4095..=-1 (unsigned huge values).
    pub(crate) fn is_errno(ret: u64) -> bool {
        ret >= (-4095i64) as u64
    }

    /// All thread ids of `pid` (`/proc/<pid>/task/*`), leader first.
    fn list_threads(pid: i32) -> Vec<i32> {
        let mut tids = vec![pid];
        if let Ok(rd) = std::fs::read_dir(format!("/proc/{pid}/task")) {
            for entry in rd.flatten() {
                if let Ok(tid) = entry.file_name().to_string_lossy().parse::<i32>() {
                    if !tids.contains(&tid) {
                        tids.push(tid);
                    }
                }
            }
        }
        tids
    }

    /// waitpid for a ptrace stop on `tid` (`__WALL`: tracees are not our
    /// children). Returns the raw wait status.
    fn wait_stop(tid: i32) -> EngineResult<libc::c_int> {
        let mut status: libc::c_int = 0;
        let r = unsafe { libc::waitpid(tid as pid_t, &mut status, libc::__WALL) };
        if r < 0 {
            let errno = unsafe { *libc::__errno_location() };
            return Err(EngineError::InvalidRequest(format!(
                "ptrace waitpid failed (errno {errno})"
            )));
        }
        if !libc::WIFSTOPPED(status) {
            return Err(EngineError::InvalidRequest(
                "tracee did not stop (exited or signaled)".into(),
            ));
        }
        Ok(status)
    }

    /// One ptrace request whose result is only success or failure.
    fn request(what: u32, tid: i32, addr: usize, data: usize) -> bool {
        unsafe {
            libc::ptrace(
                what as _,
                tid as pid_t,
                addr as *mut c_void,
                data as *mut c_void,
            ) >= 0
        }
    }

    /// The signal a stopped thread is about to receive, or 0 when it stopped
    /// because of `PTRACE_INTERRUPT`.
    fn stop_signal(status: libc::c_int) -> libc::c_int {
        if status >> 16 == libc::PTRACE_EVENT_STOP {
            0
        } else {
            libc::WSTOPSIG(status)
        }
    }

    /// Stop every thread of `pid`, leader first.
    fn hold_threads(pid: i32) -> EngineResult<Vec<Held>> {
        let mut seen: Vec<i32> = Vec::new();
        let mut held: Vec<Held> = Vec::new();
        // A running thread can start another one while we work, so repeat
        // until a pass finds nothing new.
        loop {
            let mut seized: Vec<i32> = Vec::new();
            for tid in list_threads(pid) {
                if seen.contains(&tid) {
                    continue;
                }
                seen.push(tid);
                if request(libc::PTRACE_SEIZE, tid, 0, 0) {
                    request(libc::PTRACE_INTERRUPT, tid, 0, 0);
                    seized.push(tid);
                } else if tid == pid {
                    let errno = unsafe { *libc::__errno_location() };
                    return Err(EngineError::InvalidRequest(format!(
                        "ptrace seize failed (errno {errno})"
                    )));
                }
                // Otherwise the thread exited or is already traced: skip it.
            }
            if seized.is_empty() {
                return Ok(held);
            }
            let mut leader_err = None;
            for tid in seized {
                match wait_stop(tid) {
                    Ok(status) => held.push(Held {
                        tid,
                        signal: stop_signal(status),
                    }),
                    Err(e) if tid == pid => leader_err = Some(e),
                    Err(_) => {} // exited before it stopped
                }
            }
            if let Some(e) = leader_err {
                release_threads(&held);
                return Err(e);
            }
        }
    }

    /// Let every held thread continue, delivering the signal it was owed.
    fn release_threads(held: &[Held]) {
        for h in held {
            request(libc::PTRACE_DETACH, h.tid, 0, h.signal as usize);
        }
    }

    fn getregs(tid: i32) -> EngineResult<user_regs_struct> {
        unsafe {
            let mut regs: user_regs_struct = MaybeUninit::zeroed().assume_init();
            if libc::ptrace(
                libc::PTRACE_GETREGS,
                tid as pid_t,
                0 as *mut c_void,
                &mut regs as *mut _ as *mut c_void,
            ) < 0
            {
                return Err(EngineError::InvalidRequest("PTRACE_GETREGS failed".into()));
            }
            Ok(regs)
        }
    }

    fn setregs(tid: i32, regs: &user_regs_struct) -> EngineResult<()> {
        unsafe {
            if libc::ptrace(
                libc::PTRACE_SETREGS,
                tid as pid_t,
                0 as *mut c_void,
                regs as *const _ as *mut c_void,
            ) < 0
            {
                return Err(EngineError::InvalidRequest("PTRACE_SETREGS failed".into()));
            }
            Ok(())
        }
    }

    /// Is this maps path the C library (`libc.so.6`, or `libc-2.31.so` before
    /// glibc 2.34)?
    fn is_libc(path: &str) -> bool {
        let name = path.rsplit('/').next().unwrap_or(path);
        name.starts_with("libc.so") || (name.starts_with("libc-") && name.contains(".so"))
    }

    /// Choose where to write the 3-byte syscall stub.
    ///
    /// The kernel only permits FOLL_FORCE writes (`/proc/<pid>/mem`) to
    /// read-only pages when the mapping is *private* (COW-capable); shared
    /// read-only mappings — Wine's PE image sections — refuse them.
    ///
    /// Proton also filters system calls: a blocked one raises SIGSYS instead of
    /// running. Older versions allow them from any Linux library. Newer ones use
    /// syscall user dispatch, which allows only libc while the thread runs game
    /// code. So stay inside libc: at the victim's current RIP if it is there,
    /// otherwise at the start. Other libraries, then other private executable
    /// pages, are only for targets without libc.
    fn find_stub_site(rip: usize, maps: &[MemoryRegion]) -> Option<usize> {
        let rank = |r: &MemoryRegion| match r.path.as_deref() {
            Some(p) if is_libc(p) => 0,
            Some(p) if p.contains(".so") => 1,
            Some(p) if !p.is_empty() => 2,
            _ => 3,
        };
        let mut candidates: Vec<&MemoryRegion> =
            maps.iter().filter(|r| r.executable && r.private).collect();
        candidates.sort_by_key(|r| rank(r));
        let best = *candidates.first()?;
        let at_rip = candidates
            .iter()
            .find(|r| r.start <= rip && rip + STUB_LEN <= r.end)
            .filter(|r| rank(r) == rank(best));
        Some(at_rip.map_or(best.start, |_| rip))
    }

    /// Execute one syscall inside `pid`, returning its raw result.
    ///
    /// All threads are attached (stopped) for the duration so no other
    /// thread can execute the borrowed stub page. The victim thread's
    /// registers and the stub bytes are saved and restored on every path.
    pub(crate) fn remote_syscall(
        pid: i32,
        nr: u64,
        args: [u64; 6],
        abi: Abi,
        maps: &[MemoryRegion],
    ) -> EngineResult<u64> {
        let held = hold_threads(pid)?;
        let owed = held[0].signal != 0;
        let mut late: Vec<libc::c_int> = Vec::new();
        let result = unsafe { remote_syscall_inner(pid, nr, args, abi, maps, owed, &mut late) };
        release_threads(&held);
        for signal in late {
            unsafe { libc::syscall(libc::SYS_tgkill, pid, pid, signal) };
        }
        result
    }

    /// SAFETY: all threads of `pid` must already be attached (stopped) by the
    /// caller; registers and stub bytes are restored before returning. `owed`
    /// says the victim is about to receive a signal. Signals that interrupt the
    /// stub and still have to be sent are added to `late`.
    unsafe fn remote_syscall_inner(
        pid: i32,
        nr: u64,
        args: [u64; 6],
        abi: Abi,
        maps: &[MemoryRegion],
        owed: bool,
        late: &mut Vec<libc::c_int>,
    ) -> EngineResult<u64> {
        let saved = getregs(pid)?;
        let rip = saved.rip as usize;

        let stub: [u8; STUB_LEN] = match abi {
            Abi::X86_64 => [0x0F, 0x05, 0xCC], // syscall; int3
            Abi::I386 => [0xCD, 0x80, 0xCC],   // int 0x80; int3
        };

        // Pick the stub site from the maps; if they look stale (no viable
        // page at all), re-read them fresh and retry once.
        let stub_addr = match find_stub_site(rip, maps) {
            Some(a) => a,
            None => {
                let fresh = crate::process::procfs::read_maps_raw(pid)
                    .map(|raw| crate::memory::regions::parse_maps(&raw))
                    .unwrap_or_default();
                find_stub_site(rip, &fresh).ok_or_else(|| {
                    EngineError::InvalidRequest(
                        "no private executable page available for syscall stub".into(),
                    )
                })?
            }
        };

        let saved_bytes = crate::memory::reader::read_bytes(pid, stub_addr, STUB_LEN)?;
        if saved_bytes.len() != STUB_LEN {
            return Err(EngineError::InvalidRequest(
                "cannot read stub site in target".into(),
            ));
        }

        // The stub's int3 replaces the pending signal's details, and a handler
        // must not run while every other thread is stopped. Keep the details
        // and hold back new signals until the victim is itself again.
        let mut info: libc::siginfo_t = MaybeUninit::zeroed().assume_init();
        let info_at = &mut info as *mut _ as usize;
        let keep_info = owed && request(libc::PTRACE_GETSIGINFO, pid, 0, info_at);
        let mut mask = 0u64;
        let mask_len = std::mem::size_of::<u64>();
        let keep_mask = request(PTRACE_GETSIGMASK, pid, mask_len, &mut mask as *mut _ as usize);
        if keep_mask {
            let blocked = SYNC_SIGNALS.iter().fold(!0u64, |m, s| m & !(1 << (s - 1)));
            request(PTRACE_SETSIGMASK, pid, mask_len, &blocked as *const _ as usize);
        }

        let result = (|| -> EngineResult<u64> {
            crate::memory::writer::write_bytes(pid, stub_addr, &stub)?;

            let mut regs = saved;
            match abi {
                Abi::X86_64 => {
                    regs.rax = nr;
                    regs.rdi = args[0];
                    regs.rsi = args[1];
                    regs.rdx = args[2];
                    regs.r10 = args[3];
                    regs.r8 = args[4];
                    regs.r9 = args[5];
                }
                Abi::I386 => {
                    regs.rax = nr;
                    regs.rbx = args[0];
                    regs.rcx = args[1];
                    regs.rdx = args[2];
                    regs.rsi = args[3];
                    regs.rdi = args[4];
                    regs.rbp = args[5];
                }
            }
            regs.rip = stub_addr as u64;
            // The victim may be inside a system call. Without this the kernel
            // could restart that call with our registers.
            regs.orig_rax = u64::MAX;
            setregs(pid, &regs)?;

            // Continue until the victim hits our int3.
            for _ in 0..MAX_CONT_RETRIES {
                if !request(libc::PTRACE_CONT, pid, 0, 0) {
                    return Err(EngineError::InvalidRequest("PTRACE_CONT failed".into()));
                }
                let signal = stop_signal(wait_stop(pid)?);
                if signal == 0 {
                    continue; // the interrupt we sent while it stopped for a signal
                }
                let out = getregs(pid)?;
                if signal == libc::SIGTRAP && out.rip as usize == stub_addr + STUB_LEN {
                    return Ok(out.rax);
                }
                if SYNC_SIGNALS.contains(&signal) {
                    return Err(EngineError::InvalidRequest(format!(
                        "syscall stub failed with signal {signal}"
                    )));
                }
                late.push(signal);
            }
            Err(EngineError::InvalidRequest(
                "syscall stub was not reached (signal storm?)".into(),
            ))
        })();

        // Always restore the original bytes, signal state and registers.
        let _ = crate::memory::writer::write_bytes(pid, stub_addr, &saved_bytes);
        if keep_info {
            request(libc::PTRACE_SETSIGINFO, pid, 0, info_at);
        }
        if keep_mask {
            request(PTRACE_SETSIGMASK, pid, mask_len, &mask as *const _ as usize);
        }
        let _ = setregs(pid, &saved);
        result
    }

    pub fn remote_alloc(
        pid: i32,
        size: usize,
        near: Option<usize>,
        maps: &[MemoryRegion],
    ) -> EngineResult<usize> {
        if size == 0 || size > MAX_ALLOC_SIZE {
            return Err(EngineError::InvalidRequest(format!(
                "invalid allocation size {size} (1..={MAX_ALLOC_SIZE})"
            )));
        }
        let size = (size + PAGE - 1) & !(PAGE - 1);
        let abi = detect_abi(pid);
        let (mmap_nr, _): (u64, u64) = match abi {
            Abi::X86_64 => (9, 11), // mmap, munmap
            Abi::I386 => (192, 91), // mmap2, munmap
        };

        // Candidate placement addresses, nearest first. Without a `near`
        // hint, let the kernel choose (addr=0, no FIXED flag).
        let candidates: Vec<Option<usize>> = match near {
            Some(n) => {
                let mut gaps = find_gaps(maps, n, size);
                gaps.push(None); // final fallback: kernel-chosen address
                gaps
            }
            None => vec![None],
        };

        let mut last_err = String::new();
        for cand in candidates {
            let (addr, flags) = match cand {
                Some(a) => (a as u64, MAP_PRIV_ANON | MAP_FIXED_NOREPLACE),
                None => (0, MAP_PRIV_ANON),
            };
            let ret = remote_syscall(
                pid,
                mmap_nr,
                [addr, size as u64, PROT_RWX, flags, (-1i64) as u64, 0],
                abi,
                maps,
            )?;
            if !is_errno(ret) && ret != 0 {
                return Ok(ret as usize);
            }
            last_err = format!("mmap failed (errno {})", errno_of(ret));
        }
        Err(EngineError::MemoryWriteFailed(format!(
            "remote allocation of {size} bytes failed: {last_err}"
        )))
    }

    fn errno_of(ret: u64) -> i64 {
        (ret as i64).wrapping_neg()
    }

    pub fn remote_dealloc(
        pid: i32,
        addr: usize,
        size: usize,
        maps: &[MemoryRegion],
    ) -> EngineResult<()> {
        let size = (size + PAGE - 1) & !(PAGE - 1);
        let abi = detect_abi(pid);
        let munmap_nr: u64 = match abi {
            Abi::X86_64 => 11,
            Abi::I386 => 91,
        };
        let ret = remote_syscall(
            pid,
            munmap_nr,
            [addr as u64, size as u64, 0, 0, 0, 0],
            abi,
            maps,
        )?;
        if is_errno(ret) {
            return Err(EngineError::MemoryWriteFailed(format!(
                "munmap(0x{addr:X}, {size}) failed (errno {})",
                errno_of(ret)
            )));
        }
        Ok(())
    }

    /// Free address gaps within ±2 GiB of `near`, page-aligned, ordered by
    /// distance from `near` (so the first successful FIXED_NOREPLACE mmap is
    /// as close as possible).
    fn find_gaps(maps: &[MemoryRegion], near: usize, size: usize) -> Vec<Option<usize>> {
        let lo = near.saturating_sub(NEAR_WINDOW as usize).max(0x10000);
        let hi = near.saturating_add(NEAR_WINDOW as usize);
        let mut regions: Vec<(usize, usize)> = maps
            .iter()
            .map(|m| (m.start.max(lo), m.end.min(hi)))
            .filter(|(s, e)| s < e)
            .collect();
        regions.sort_unstable();

        let mut gaps: Vec<usize> = Vec::new();
        let mut cursor = lo;
        for (s, e) in regions {
            if s > cursor && s - cursor >= size {
                gaps.push(cursor);
            }
            cursor = cursor.max(e);
        }
        if hi > cursor && hi - cursor >= size {
            gaps.push(cursor);
        }
        gaps.sort_by_key(|g| g.abs_diff(near));
        gaps.into_iter().map(Some).collect()
    }
}
