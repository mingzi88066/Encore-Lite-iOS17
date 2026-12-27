#import "Install.h"
#import "../Localization.h"
#include <fcntl.h>
#include <objc/message.h>
#include <unistd.h>
#include <zlib.h>

// ---- the app's Info.plist, from the IPA --------------------------------------
static uint32_t u16(const uint8_t *p) { return p[0] | p[1] << 8; }
static uint32_t u32(const uint8_t *p) { return u16(p) | u16(p + 2) << 16; }
static uint64_t u64(const uint8_t *p) { return u32(p) | (uint64_t)u32(p + 4) << 32; }

static NSData *readAt(int fd, uint64_t at, size_t size) {
    NSMutableData *d = [NSMutableData dataWithLength:size];
    ssize_t n = pread(fd, d.mutableBytes, size, (off_t)at);
    if (n < 0) return nil;
    d.length = (NSUInteger)n;
    return d;
}

static NSData *entryData(int fd, const uint8_t *entry) {
    uint32_t method = u16(entry + 10), packed = u32(entry + 20), size = u32(entry + 24);
    uint64_t at = u32(entry + 42);
    if (packed > (16 << 20) || size > (16 << 20)) return nil;
    if (at == 0xFFFFFFFF) {                                 // zip64: the only field that can need it for a small file
        const uint8_t *extra = entry + 46 + u16(entry + 28), *end = extra + u16(entry + 30);
        for (; extra + 12 <= end; extra += 4 + u16(extra + 2)) if (u16(extra) == 1) { at = u64(extra + 4); break; }
    }
    NSData *local = readAt(fd, at, 30);
    if (local.length < 30 || u32(local.bytes) != 0x04034b50) return nil;
    const uint8_t *l = local.bytes;
    NSData *body = readAt(fd, at + 30 + u16(l + 26) + u16(l + 28), packed);
    if (body.length != packed) return nil;
    if (method == 0) return body;
    if (method != 8) return nil;
    NSMutableData *out = [NSMutableData dataWithLength:size];
    z_stream s = {0};
    if (inflateInit2(&s, -15) != Z_OK) return nil;
    s.next_in = (Bytef *)body.bytes; s.avail_in = packed; s.next_out = out.mutableBytes; s.avail_out = size;
    int result = inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return result == Z_STREAM_END && s.total_out == size ? out : nil;
}

static NSDictionary *infoOfIPA(NSString *ipa) {
    int fd = open(ipa.fileSystemRepresentation, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return nil;
    uint64_t length = (uint64_t)lseek(fd, 0, SEEK_END), tailSize = MIN(length, 65536 + 22 + 20), start = 0, size = 0;
    NSData *tail = readAt(fd, length - tailSize, (size_t)tailSize), *found = nil;
    const uint8_t *t = tail.bytes;
    for (NSInteger i = (NSInteger)tail.length - 22; i >= 0; i--) {
        if (u32(t + i) != 0x06054b50) continue;             // end of the central directory
        size = u32(t + i + 12); start = u32(t + i + 16);
        if ((start == 0xFFFFFFFF || size == 0xFFFFFFFF) && i >= 20 && u32(t + i - 20) == 0x07064b50) {
            NSData *end = readAt(fd, u64(t + i - 12), 56);
            if (end.length == 56 && u32(end.bytes) == 0x06064b50) { size = u64((const uint8_t *)end.bytes + 40); start = u64((const uint8_t *)end.bytes + 48); }
        }
        break;
    }
    if (size && size < (256 << 20) && start < length) {
        NSData *directory = readAt(fd, start, (size_t)size);
        const uint8_t *d = directory.bytes; size_t n = directory.length;
        for (size_t at = 0; at + 46 <= n && u32(d + at) == 0x02014b50;) {
            size_t name = u16(d + at + 28), next = at + 46 + name + u16(d + at + 30) + u16(d + at + 32);
            if (next > n) break;
            NSString *path = [[NSString alloc] initWithBytes:d + at + 46 length:name encoding:NSUTF8StringEncoding];
            NSArray *parts = path.pathComponents;
            if (parts.count == 3 && [parts[0] isEqual:@"Payload"] && [[parts[1] pathExtension] isEqual:@"app"] && [parts[2] isEqual:@"Info.plist"]) { found = entryData(fd, d + at); break; }
            at = next;
        }
    }
    close(fd);
    id info = found ? [NSPropertyListSerialization propertyListWithData:found options:0 format:nil error:nil] : nil;
    return [info isKindOfClass:NSDictionary.class] ? info : nil;
}

// ---- installing --------------------------------------------------------------
static NSString *text(id value) { return [value isKindOfClass:NSString.class] ? value : nil; }

// While this file exists, encore-patch has not made the app ready and EncoreLaunch does not let it start (launch/Waiting.h).
// It has the path of the installed copy that the new one replaces.
static NSString *markOf(NSString *identifier) { return [@"/private/var/tmp/encore-decrypted" stringByAppendingPathComponent:identifier]; }

static NSString *installedPath(NSString *identifier) {
    NSString *base = @"/private/var/containers/Bundle/Application";
    NSFileManager *fm = NSFileManager.defaultManager;
    for (NSString *uuid in [fm contentsOfDirectoryAtPath:base error:nil]) {
        NSString *folder = [base stringByAppendingPathComponent:uuid];
        for (NSString *name in [fm contentsOfDirectoryAtPath:folder error:nil]) {
            if (![name.pathExtension isEqual:@"app"]) continue;
            NSString *app = [folder stringByAppendingPathComponent:name];
            if ([[NSDictionary dictionaryWithContentsOfFile:[app stringByAppendingPathComponent:@"Info.plist"]][@"CFBundleIdentifier"] isEqual:identifier]) return app;
        }
    }
    return nil;
}

static NSString *install(NSString *ipa, NSString *identifier, NSDictionary *metadata, void (^progress)(NSString *)) {
    id workspace = ((id (*)(id, SEL))objc_msgSend)(NSClassFromString(@"LSApplicationWorkspace"), NSSelectorFromString(@"defaultWorkspace"));
    SEL run = NSSelectorFromString(@"installApplication:withOptions:error:usingBlock:");
    if (![workspace respondsToSelector:run]) return ELText(@"This iOS version has no installer Encore Lite knows.", @"Encore Lite 不支持此版本 iOS 的安装方式。");
    NSDictionary *options = @{
        @"CFBundleIdentifier": identifier, @"AllowInstallLocalProvisioned": @YES,
        @"iTunesMetadata": [NSPropertyListSerialization dataWithPropertyList:metadata format:NSPropertyListBinaryFormat_v1_0 options:0 error:nil],
    };
    NSError *error = nil;
    BOOL ok = ((BOOL (*)(id, SEL, NSURL *, NSDictionary *, NSError **, void (^)(NSDictionary *)))objc_msgSend)(workspace, run, [NSURL fileURLWithPath:ipa], options, &error, ^(NSDictionary *step) {
        NSNumber *percent = [step isKindOfClass:NSDictionary.class] ? step[@"PercentComplete"] : nil;
        if ([percent isKindOfClass:NSNumber.class]) progress([NSString stringWithFormat:ELText(@"Installing… %d%%", @"正在安装… %d%%"), percent.intValue]);
    });
    NSLog(@"encore-install: %@ %d %@", identifier, ok, error);
    return ok ? nil : [NSString stringWithFormat:ELText(@"iOS did not install the app: %@", @"iOS 未能安装此 App（%@）"), error.localizedDescription ?: ELText(@"unknown error", @"未知错误")];
}

// encore-patch signs the app again, and adapts it if it needs a newer iOS. Then it removes the mark.
static NSString *waitUntilReady(NSString *identifier, NSString *state) {
    NSString *failures = [state stringByAppendingPathComponent:@"failures.plist"];
    NSDictionary *old = [NSDictionary dictionaryWithContentsOfFile:failures][identifier];      // of an earlier installation
    for (NSDate *start = NSDate.date; -start.timeIntervalSinceNow < 600; sleep(1)) @autoreleasepool {
        if (access(markOf(identifier).fileSystemRepresentation, F_OK)) return nil;
        NSDictionary *failure = [NSDictionary dictionaryWithContentsOfFile:failures][identifier];
        if (failure && ![failure isEqual:old]) return [NSString stringWithFormat:ELText(@"The app is installed but could not be made ready: %@", @"App 已安装，但适配失败（%@）"), failure[@"reason"]];
    }
    return ELText(@"The app is installed, but preparing it is taking too long. Export the logs to see why.", @"App 已安装，但适配超时。请导出日志查看原因。");
}

void EncoreInstallIPA(NSString *ipa, NSString *itemID, NSString *name, NSString *state, void (^progress)(NSString *), void (^completion)(NSString *)) {
    void (^report)(NSString *) = ^(NSString *message) { dispatch_async(dispatch_get_main_queue(), ^{ progress(message); }); };
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *info = infoOfIPA(ipa);
        NSString *identifier = text(info[@"CFBundleIdentifier"]), *minimum = text(info[@"MinimumOSVersion"]), *error = nil;
#ifndef ENCORE_MAX_TARGET_IOS
#define ENCORE_MAX_TARGET_IOS 26
#endif
        if (!identifier.length || [identifier containsString:@"/"] || [identifier hasPrefix:@"."]) error = ELText(@"The download is not an app iOS can read.", @"iOS 无法将下载的文件识别为 App。");
        else if (minimum.intValue >= ENCORE_MAX_TARGET_IOS) error = [NSString stringWithFormat:ELText(@"This app needs iOS %@. Encore Lite adapts apps below iOS %d.", @"此 App 需要 iOS %@。Encore Lite 可适配低于 iOS %d 的 App。"), minimum, ENCORE_MAX_TARGET_IOS];
        else {
            NSMutableDictionary *metadata = [@{@"itemId": @(itemID.longLongValue), @"softwareVersionBundleId": identifier, @"kind": @"software",
                                               // Which release this is, in Apple's own numbering, is not known. Without a number the App Store
                                               // takes the app for an old one: it shows UPDATE and may replace it. So: newer than any.
                                               @"softwareVersionExternalIdentifier": @(INT32_MAX)} mutableCopy];
            if (name.length) metadata[@"itemName"] = name;
            metadata[@"bundleShortVersionString"] = text(info[@"CFBundleShortVersionString"]);
            metadata[@"bundleVersion"] = text(info[@"CFBundleVersion"]);
            report(ELText(@"Installing…", @"正在安装…"));
            NSString *mark = markOf(identifier);
            [NSFileManager.defaultManager createDirectoryAtPath:mark.stringByDeletingLastPathComponent withIntermediateDirectories:YES attributes:nil error:nil];
            if (![(installedPath(identifier) ?: @"") writeToFile:mark atomically:YES encoding:NSUTF8StringEncoding error:nil]) error = ELText(@"Could not prepare the installation.", @"无法完成安装准备。");
            else if ((error = install(ipa, identifier, metadata, report))) unlink(mark.fileSystemRepresentation);
        }
        unlink(ipa.fileSystemRepresentation);
        if (!error) { report(ELText(@"Preparing the app for this iPhone…", @"正在为此设备适配 App…")); error = waitUntilReady(identifier, state); }
        dispatch_async(dispatch_get_main_queue(), ^{ completion(error); });
    });
}
