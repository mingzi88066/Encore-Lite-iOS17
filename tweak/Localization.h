#import <Foundation/Foundation.h>
#include <unistd.h>

// The control app owns the .strings tables. SpringBoard, the App Store and
// encore-patch have different main bundles, so their messages travel with them.
#define EL(key) NSLocalizedString(key, nil)

static inline BOOL ELUsesChinese(void) {
    static BOOL chinese;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSArray *languages = NSLocale.preferredLanguages;
#if !TARGET_OS_OSX
        // launchd runs encore-patch as root. Notifications are for the mobile user.
        if (geteuid() == 0) {
            id mobile = CFBridgingRelease(CFPreferencesCopyValue(CFSTR("AppleLanguages"), kCFPreferencesAnyApplication,
                                                                CFSTR("mobile"), kCFPreferencesAnyHost));
            if ([mobile isKindOfClass:NSArray.class] && [mobile count]) languages = mobile;
        }
#endif
        // 中文版：系统首选语言为英语时用英文，其他语言（含简体/繁体中文）一律回退到简体中文。
        NSString *first = [languages.firstObject isKindOfClass:NSString.class] ? [languages.firstObject lowercaseString] : @"zh-hans";
        chinese = ![first hasPrefix:@"en"];
    });
    return chinese;
}

static inline NSString *ELText(NSString *english, NSString *chinese) {
    return ELUsesChinese() ? chinese : english;
}

// State files and logs keep the original diagnostic. Translate known messages
// only at display time and preserve unknown details from the OS or other tools.
static inline NSString *ELReason(NSString *reason) {
    if (![reason isKindOfClass:NSString.class] || !reason.length || !ELUsesChinese()) return reason;
    static NSDictionary<NSString *, NSString *> *messages, *prefixes, *suffixes;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        messages = @{
            @"iOS stopped it before it was finished, probably because memory was short": @"iOS 提前终止了任务，可能是内存不足",
            @"not enough free space": @"可用存储空间不足",
            @"the check did not finish": @"检查未完成",
            @"its program could not be rewritten": @"无法改写主程序",
            @"cannot write the record": @"无法写入记录",
            @"unknown error": @"未知错误",
            @"an older format, and nothing is missing": @"旧格式，且没有缺失项",
        };
        prefixes = @{
            @"an app cannot be exported on ": @"无法在此系统导出 App：",
            @"decryption failed (": @"解密失败 (",
            @"encore-patch ended unexpectedly (": @"encore-patch 意外退出 (",
            @"cannot copy the app: ": @"无法复制 App，",
            @"cannot remove the mark: ": @"无法移除标记，",
            @"cannot read ": @"无法读取 ",
            @"cannot write ": @"无法写入 ",
            @"cannot create ": @"无法创建 ",
            @"cannot keep ": @"无法备份 ",
            @"cannot sign ": @"无法签名 ",
            @"missing ": @"缺少 ",
            @"no App Store files kept for ": @"未保留以下 App 的原始文件：",
            @"the kept copy of ": @"备份的原始文件 ",
            @"cannot lock ": @"无法锁定 ",
        };
        suffixes = @{
            @" is still encrypted": @" 仍处于加密状态",
            @" is not one that Encore Lite patches": @" 不是 Encore Lite 会打补丁的 App",
            @" cannot be read": @" 无法读取",
            @" is not installed": @" 尚未安装",
            @" is not patched": @" 尚未打补丁",
            @" is patched already": @" 已打过补丁",
            @" is not as the App Store delivered it": @" 与 App Store 原版不符",
            @" disappeared": @" 已不存在",
            @" supports iOS 16 already": @" 已支持 iOS 16",
            @" supports iOS 17 already": @" 已支持 iOS 17",
            @" has no libraries of Encore Lite in it": @" 未包含 Encore Lite 兼容库",
            @" was reinstalled or updated since; nothing to restore": @" 已重新安装或更新，无法恢复",
            @" was only signed again, and does not open without that": @" 仅重新签名过，恢复后将无法打开",
            @" still needs them, patch it first": @" 仍需使用这些文件，请先打补丁",
            @" exports nothing": @" 不包含任何导出符号",
            @" is missing": @" 缺失",
            @" were deleted: get it from the App Store again": @" 的 App Store 原始文件已被删除：请重新从 App Store 下载",
        };
    });
    if (messages[reason]) return messages[reason];
    for (NSString *prefix in prefixes)
        if ([reason hasPrefix:prefix]) return [prefixes[prefix] stringByAppendingString:[reason substringFromIndex:prefix.length]];
    for (NSString *suffix in suffixes)
        if ([reason hasSuffix:suffix]) return [[reason substringToIndex:reason.length - suffix.length] stringByAppendingString:suffixes[suffix]];
    if ([reason containsString:@" cannot open its encryption"] && [reason containsString:@" needs iOS "]) {
        NSRange needs = [reason rangeOfString:@" needs iOS "];
        NSString *name = [reason substringToIndex:needs.location];
        NSString *rest = [reason substringFromIndex:NSMaxRange(needs)];
        NSRange colon = [rest rangeOfString:@": iOS "];
        if (colon.location != NSNotFound) {
            NSString *wanted = [rest substringToIndex:colon.location];
            NSString *tail = [rest substringFromIndex:NSMaxRange(colon)];
            NSRange space = [tail rangeOfString:@" "];
            if (space.location != NSNotFound)
                return [NSString stringWithFormat:@"%@ 需要 iOS %@，iOS %@ 无法解密此 App", name, wanted, [tail substringToIndex:space.location]];
        }
    }
    return reason;
}
