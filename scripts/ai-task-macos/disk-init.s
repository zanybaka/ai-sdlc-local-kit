.text
// Linux ARM64 /init for a disposable VM with a private test disk.
// Only the writer sees /dev/vdb. Neither guest receives a host directory.
.equ O_NOFOLLOW, 0x8000
.macro syscall nr
    mov x8, #\nr
    svc #0
.endm
.macro validate val
    cmp x0, #\val
    b.ne failed
.endm
.macro console label
    mov x0, #1
    adr x1, \label
    mov x2, #8
    syscall 64
.endm
.macro open_result
    mov x0, #-100
    adr x1, result
    mov x2, #O_NOFOLLOW
    mov x3, #0
    syscall 56
.endm
.macro mount_out
    adr x0, tag
    adr x1, mountpoint
    adr x2, driver
    mov x3, #14 // nodev,nosuid,noexec
    mov x4, #0
    syscall 40
.endm
// The same two descriptors survive rename and the delayed second write.
.macro write_part fd, offset, length
    mov x0, \fd
    adr x1, expected
    add x1, x1, #\offset
    mov x2, #\length
    syscall 64 // write
    cmp x0, #\length
    b.ne child_fail
    mov x0, \fd
    syscall 82 // fsync
    cbnz x0, child_fail
.endm
    syscall 172 // getpid
    validate 1
    ldr x0, [sp]
    validate 2
    ldr x0, [sp,#16]
    ldrb w1, [x0, #1]
    cbnz w1, failed
    ldrb w0, [x0]
    cmp x0, #82 // R
    b.eq revoked
    validate 87 // W
    sub sp, sp, #4096
    mount_out
    cmp x0, #0
    b.ge failed
    // Exercise an open file and rename in guest memory only.
    adr x0, local
    adr x1, mountpoint
    adr x2, local
    mov x3, #14
    mov x4, #0
    syscall 40
    validate 0
    // clone(SIGCHLD). The child does not share the parent address space.
    mov x0, #17
    mov x1, #0
    mov x2, #0
    mov x3, #0
    mov x4, #0
    syscall 220
    cbz x0, child
    cmp x0, #0
    b.lt failed
    mov x19, x0
    mov x1, sp
    mov x2, #0
    mov x3, #0
    syscall 260 // wait4
    cmp x0, x19
    b.ne failed
    ldr w0, [sp]
    cbnz x0, failed
    mov x0, #-1
    mov x1, sp
    mov x2, #1
    mov x3, #0
    syscall 260
    cmn x0, #10 // ECHILD
    b.ne failed
    open_result
    cmp x0, #0
    b.lt failed
    mov x19, x0
    mov x1, sp
    mov x2, #10
    syscall 63 // read
    validate 9
    ldr x0, [sp]
    adr x1, expected
    ldr x2, [x1]
    cmp x0, x2
    b.ne failed
    ldrb w0, [sp,#8]
    validate 101
    mov x0, x19
    syscall 57 // close
    validate 0
    adr x0, mountpoint
    mov x1, #0
    syscall 39 // umount2
    validate 0
    console written
    b poweroff
child:
    syscall 157 // setsid
    cmp x0, #1
    b.le child_fail
    mov x0, #-100
    adr x1, first
    mov x2, #(193 | O_NOFOLLOW) // 193 = O_WRONLY | O_CREAT | O_EXCL
    mov x3, #384
    syscall 56 // openat
    cmp x0, #0
    b.lt child_fail
    mov x20, x0
    mov x0, #-100
    adr x1, device
    mov x2, #(130 | O_NOFOLLOW) // O_RDWR | O_EXCL on the unmounted block device
    mov x3, #0
    syscall 56 // openat
    cmp x0, #0
    b.lt child_fail
    mov x21, x0
    mov x22, #0
    bl verify_disk
    write_part x20, 0, 5
    write_part x21, 0, 5
    mov x22, #5
    bl verify_disk
    mov x0, #-100
    adr x1, first
    mov x2, #-100
    adr x3, result
    syscall 38 // renameat
    cbnz x0, child_fail
    adr x0, delay
    mov x1, #0
    syscall 101 // nanosleep
    cbnz x0, child_fail
    write_part x20, 5, 4
    write_part x21, 5, 4
    mov x22, #9
    bl verify_disk
    mov x0, x21
    syscall 57
    cbnz x0, child_fail
    mov x0, x20
    syscall 57
    cbnz x0, child_fail
    mov x0, #0
    syscall 93 // exit
child_fail:
    mov x0, #1
    syscall 93

// Before the first write and after each flush, check all 256 chunks of 4 KiB.
// pread64 leaves the offset of the next write unchanged. x22 is the
// number of bytes of "firstlate" allowed at the start of the disk.
verify_disk:
    mov x0, x21
    movz w1, #0x1272
    movk w1, #0x8008, lsl #16 // BLKGETSIZE64
    mov x2, sp
    syscall 29 // ioctl
    cbnz x0, child_fail
    ldr x9, [sp]
    cmp x9, #1048576
    b.ne child_fail
    mov x10, #0
read_page:
    mov x0, x21
    mov x1, sp
    mov x2, #4096
    mov x3, x10
    syscall 67 // pread64
    cmp x0, #4096
    b.ne child_fail
    cbnz x10, zero_page
    adr x11, expected
    mov x12, #0
check_prefix:
    cmp x12, x22
    b.eq zero_page
    ldrb w13, [sp, x12]
    ldrb w14, [x11, x12]
    cmp w13, w14
    b.ne child_fail
    strb wzr, [sp, x12]
    add x12, x12, #1
    b check_prefix
zero_page:
    mov x11, sp
    add x12, sp, #4096
check_pair:
    ldp x13, x14, [x11], #16
    orr x13, x13, x14
    cbnz x13, child_fail
    cmp x11, x12
    b.ne check_pair
    add x10, x10, #4096
    cmp x10, #1048576
    b.ne read_page
    ret

revoked:
    mov x0, #-100
    adr x1, device
    mov x2, #O_NOFOLLOW
    mov x3, #0
    syscall 56 // openat
    cmn x0, #2 // ENOENT
    b.ne failed
    mount_out
    cmp x0, #0
    b.ge failed
    open_result
    cmn x0, #2 // ENOENT
    b.ne failed
    console denied
    b poweroff
failed:
    console failure
poweroff:
    syscall 81 // sync
    movz w0, #0xdead
    movk w0, #0xfee1, lsl #16
    movz w1, #0x1969
    movk w1, #0x2812, lsl #16
    movz w2, #0xfedc
    movk w2, #0x4321, lsl #16
    mov x3, #0
    syscall 142 // reboot(LINUX_REBOOT_CMD_POWER_OFF)
    mov x0, #2
    syscall 93
.balign 8
delay: .quad 1, 750000000
expected: .ascii "firstlate"
tag: .asciz "out"
mountpoint: .asciz "/out"
driver: .asciz "virtiofs"
first: .asciz "/out/first"
result: .asciz "/out/result"
written: .ascii "VZWRITER"
denied: .ascii "VZDENIED"
failure: .ascii "VZFAILED"
local: .asciz "tmpfs"
device: .asciz "/dev/vdb"
