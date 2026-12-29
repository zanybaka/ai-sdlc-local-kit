#import <CommonCrypto/CommonDigest.h>
#import <Foundation/Foundation.h>
#import <Virtualization/Virtualization.h>
#import <fcntl.h>
#import <sys/stat.h>
#import <time.h>
#import <unistd.h>

@interface Controller : NSObject<VZVirtualMachineDelegate>
@end

static Controller *controller;
static VZVirtualMachine *vm;
static NSURL *kernel, *image, *out;
static NSPipe *serial;
static const char *nonce;
static int slot = -1;
static BOOL writing, started, timedOut;
static uint64_t deadline;

static void require(BOOL ok, const char *stage) {
    if (!ok) {
        fprintf(stderr, "vz-runner refused at %s\n", stage);
        exit(1);
    }
}

#ifdef KIT_DISK_PROBE
static void requireVZ(BOOL ok, const char *stage, NSError *error) {
    if (!ok || error) {
        fprintf(stderr, "vz-runner error code=%ld\n", (long)error.code);
        require(NO, stage);
    }
}
#else
#define requireVZ(ok, stage, error) require(ok, stage)
#endif

static NSURL *checkedPath(const char *path, BOOL directory) {
    struct stat s;
    char resolved[PATH_MAX];
    require(path[0] == '/' && realpath(path, resolved) && !strcmp(path, resolved)
            && !lstat(path, &s), "canonical path");
    require(directory ? S_ISDIR(s.st_mode) : S_ISREG(s.st_mode), "file type");
    return [NSURL fileURLWithPath:@(path) isDirectory:directory];
}

#ifdef KIT_DISK_PROBE
// Keep the original file open across both boots so its inode cannot
// be recycled. Only the owner may create the slot or publish the result.
enum { diskSize = 1024 * 1024 };
static int raw = -1;

static void checkIdentity(void) {
    struct stat dir, current, file, opened;
    require(!fstat(slot, &dir) && !lstat(out.fileSystemRepresentation, &current)
            && dir.st_dev == current.st_dev && dir.st_ino == current.st_ino
            && S_ISDIR(current.st_mode) && current.st_uid == geteuid()
            && (current.st_mode & 07777) == 0700, "output directory identity");
    NSArray *names = [NSFileManager.defaultManager contentsOfDirectoryAtPath:out.path error:nil];
    require(names && [names isEqualToArray:@[@"result.raw"]], "slot contents");
    require(!fstatat(slot, "result.raw", &file, AT_SYMLINK_NOFOLLOW)
            && S_ISREG(file.st_mode) && file.st_nlink == 1 && file.st_dev == dir.st_dev
            && file.st_uid == geteuid() && (file.st_mode & 07777) == 0600
            && file.st_size == diskSize, "output type");
    if (raw < 0) raw = openat(slot, "result.raw", O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    require(raw >= 0 && !fstat(raw, &opened) && opened.st_dev == file.st_dev
            && opened.st_ino == file.st_ino && opened.st_nlink == 1
            && opened.st_size == diskSize && opened.st_mode == file.st_mode
            && opened.st_uid == file.st_uid, "output open");
}

static void checkSlot(BOOL initial) {
    checkIdentity();
    unsigned char expected[16384] = {0}, actual[sizeof(expected)];
    if (!initial) memcpy(expected, "firstlate", 9);
    for (off_t pos = 0; pos < diskSize; pos += sizeof(actual)) {
        require(pread(raw, actual, sizeof(actual), pos) == sizeof(actual)
                && !memcmp(actual, expected, sizeof(actual)), "output changed");
        if (!pos) memset(expected, 0, 9);
    }
    checkIdentity();
}
#else
static void checkSlot(BOOL empty) {
    struct stat original, current;
    require(!fstat(slot, &original) && !lstat(out.fileSystemRepresentation, &current)
            && original.st_dev == current.st_dev && original.st_ino == current.st_ino
            && S_ISDIR(current.st_mode) && current.st_uid == geteuid()
            && !(current.st_mode & 0022), "output directory identity");
    NSArray *names = [NSFileManager.defaultManager contentsOfDirectoryAtPath:out.path error:nil];
    require(names && [names isEqualToArray:(empty ? @[] : @[@"result"])], "slot contents");
    if (empty) return;
    // The guest is already stopped. Never open devices or follow links.
    struct stat file, after;
    require(!fstatat(slot, "result", &file, AT_SYMLINK_NOFOLLOW)
            && S_ISREG(file.st_mode) && file.st_nlink == 1, "output type");
    int fd = openat(slot, "result", O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    require(fd >= 0 && !fstat(fd, &after) && file.st_dev == after.st_dev
            && file.st_ino == after.st_ino, "output open");
    CC_SHA256_CTX hash;
    unsigned char buf[16384], digest[CC_SHA256_DIGEST_LENGTH];
    require(CC_SHA256_Init(&hash), "hash init");
    off_t total = 0;
    ssize_t n;
    while ((n = read(fd, buf, sizeof(buf))) > 0) {
        total += n;
        require(total <= file.st_size && CC_SHA256_Update(&hash, buf, (CC_LONG)n), "hash read");
    }
    require(!n && total == file.st_size && CC_SHA256_Final(digest, &hash)
            && !close(fd), "output read");
    static struct stat saved;
    static unsigned char previous[CC_SHA256_DIGEST_LENGTH];
    if (writing) {
        saved = file;
        memcpy(previous, digest, sizeof(digest));
    } else {
        require(saved.st_ino == file.st_ino && saved.st_dev == file.st_dev
                && saved.st_size == file.st_size
                && !memcmp(previous, digest, sizeof(digest)), "output changed");
    }
}
#endif

static void boot(BOOL grant) {
    require(clock_gettime_nsec_np(CLOCK_MONOTONIC) < deadline, "launch deadline");
    writing = grant;
    started = NO;
    VZLinuxBootLoader *loader = [[VZLinuxBootLoader alloc] initWithKernelURL:kernel];
    loader.commandLine = [NSString stringWithFormat:
        @"console=hvc0 loglevel=0 init=/init root=/dev/vda rootfstype=iso9660 rootwait ro panic=0 -- %@",
        grant ? @"W" : @"R"];
    VZVirtualMachineConfiguration *cfg = [VZVirtualMachineConfiguration new];
    cfg.platform = [[VZGenericPlatformConfiguration alloc] init];
    cfg.CPUCount = 1;
    cfg.memorySize = 512 * 1024 * 1024;
    cfg.bootLoader = loader;
#ifdef KIT_DISK_PROBE
    NSError *error = nil;
    VZDiskImageStorageDeviceAttachment *disk = [[VZDiskImageStorageDeviceAttachment alloc]
        initWithURL:image readOnly:YES error:&error];
    requireVZ(disk && disk.readOnly, "read-only image", error);
#else
    VZDiskImageStorageDeviceAttachment *disk = [[VZDiskImageStorageDeviceAttachment alloc]
        initWithURL:image readOnly:YES error:nil];
    require(disk && disk.readOnly, "read-only image");
#endif
    cfg.storageDevices = @[[[VZVirtioBlockDeviceConfiguration alloc] initWithAttachment:disk]];
    if (grant) {
#ifdef KIT_DISK_PROBE
        NSURL *url = [out URLByAppendingPathComponent:@"result.raw" isDirectory:NO];
        VZDiskImageStorageDeviceAttachment *data = [[VZDiskImageStorageDeviceAttachment alloc]
            initWithURL:url readOnly:NO cachingMode:VZDiskImageCachingModeUncached
            synchronizationMode:VZDiskImageSynchronizationModeFull error:&error];
        requireVZ(data && !data.readOnly && [data.URL isEqual:url]
                  && data.cachingMode == VZDiskImageCachingModeUncached
                  && data.synchronizationMode == VZDiskImageSynchronizationModeFull, "result disk", error);
        cfg.storageDevices = @[cfg.storageDevices.firstObject,
            [[VZVirtioBlockDeviceConfiguration alloc] initWithAttachment:data]];
        checkSlot(YES);
#else
        VZSharedDirectory *shared = [[VZSharedDirectory alloc] initWithURL:out readOnly:NO];
        VZVirtioFileSystemDeviceConfiguration *fs = [[VZVirtioFileSystemDeviceConfiguration alloc] initWithTag:@"out"];
        fs.share = [[VZSingleDirectoryShare alloc] initWithDirectory:shared];
        cfg.directorySharingDevices = @[fs];
#endif
    }
    serial = [NSPipe pipe];
    VZVirtioConsoleDeviceSerialPortConfiguration *port = [[VZVirtioConsoleDeviceSerialPortConfiguration alloc] init];
    port.attachment = [[VZFileHandleSerialPortAttachment alloc] initWithFileHandleForReading:nil
        fileHandleForWriting:serial.fileHandleForWriting];
    cfg.serialPorts = @[port];
#ifdef KIT_DISK_PROBE
    NSUInteger disks = grant ? 2 : 1;
    require(!cfg.networkDevices.count && !cfg.socketDevices.count && cfg.storageDevices.count == disks
            && !cfg.directorySharingDevices.count, "configuration");
    BOOL valid = [cfg validateWithError:&error];
    requireVZ(valid, "configuration", error);
#else
    require(!cfg.networkDevices.count && !cfg.socketDevices.count && cfg.storageDevices.count == 1
            && cfg.directorySharingDevices.count == (grant ? 1 : 0)
            && [cfg validateWithError:nil], "configuration");
#endif
    vm = [[VZVirtualMachine alloc] initWithConfiguration:cfg];
    vm.delegate = controller;
    [vm startWithCompletionHandler:^(NSError *err) {
        requireVZ(!err && vm.state == VZVirtualMachineStateRunning, "guest launch", err);
#ifdef KIT_DISK_PROBE
        require(!vm.directorySharingDevices.count, "running shares");
        started = YES;
        fprintf(stderr, "running shares=0 disks=%lu\n", disks);
#else
        require(vm.directorySharingDevices.count == (writing ? 1 : 0), "running shares");
        started = YES;
        fprintf(stderr, "running shares=%lu\n", vm.directorySharingDevices.count);
#endif
    }];
}

@implementation Controller
- (void)guestDidStopVirtualMachine:(VZVirtualMachine *)machine {
    require(vm == machine && started && !timedOut && vm.state == VZVirtualMachineStateStopped,
            "guest shutdown");
    fprintf(stderr, "guestDidStopVirtualMachine stopped=1\n");
#ifndef KIT_DISK_PROBE
    if (writing) {
        VZVirtioFileSystemDevice *device = (VZVirtioFileSystemDevice *)vm.directorySharingDevices.firstObject;
        require([device isKindOfClass:VZVirtioFileSystemDevice.class] && device.share, "share identity");
        device.share = nil;
        require(!device.share, "share detach");
        fprintf(stderr, "share detached\n");
    }
#endif
    vm.delegate = nil;
    vm = nil;
    dispatch_async(dispatch_get_main_queue(), ^{
        @autoreleasepool {
            require([serial.fileHandleForWriting closeAndReturnError:nil], "serial write close");
            NSData *data = [serial.fileHandleForReading readDataToEndOfFile];
            require([serial.fileHandleForReading closeAndReturnError:nil], "serial read close");
            serial = nil;
            const char *expected = writing ? "VZWRITER" : "VZDENIED";
            require(data.length == 8 && !memcmp(data.bytes, expected, 8), "guest result");
            fprintf(stderr, "%s serial=closed\n", expected);
            checkSlot(NO);
            if (writing) {
                boot(NO);
                return;
            }
#ifdef KIT_DISK_PROBE
            require(!close(raw), "session close");
#endif
            require(!close(slot) && !timedOut && clock_gettime_nsec_np(CLOCK_MONOTONIC) < deadline,
                    "session close");
#ifdef KIT_DISK_PROBE
            require(printf("DISK-STOPPED %s\n", nonce) == 46 && !fflush(stdout), "receipt");
#else
            require(printf("STOPPED %s\n", nonce) == 41 && !fflush(stdout), "receipt");
#endif
            exit(0);
        }
    });
}
- (void)virtualMachine:(VZVirtualMachine *)machine didStopWithError:(NSError *)error {
    requireVZ(NO, "guest error", error);
}
@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        alarm(24);
        deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 18*NSEC_PER_SEC;
        require(argc == 5 && strlen(argv[4]) == 32
                && strspn(argv[4], "0123456789abcdef") == 32, "arguments");
        nonce = argv[4];
        kernel = checkedPath(argv[1], NO);
        image = checkedPath(argv[2], NO);
        out = checkedPath(argv[3], YES);
        require([out.lastPathComponent isEqualToString:@"out"], "slot name");
        slot = open(argv[3], O_DIRECTORY | O_NOFOLLOW | O_RDONLY | O_CLOEXEC);
        checkSlot(YES);
        require(VZVirtualMachine.isSupported, "virtualization");
        controller = [Controller new];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 18*NSEC_PER_SEC), dispatch_get_main_queue(), ^{
            timedOut = YES;
            require(vm.canStop, "timeout");
            [vm stopWithCompletionHandler:^(NSError *error) {
                requireVZ(NO, "forced stop", error);
            }];
        });
        boot(YES);
    }
    dispatch_main();
}
