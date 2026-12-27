#!/usr/bin/env python3
"""在 macOS CI 中编译中文版改动过的组件，并基于官方 iOS 17.0 发布 deb 重新打包。

    python3 scripts/ci_zh_patch.py --edition ios17
    python3 scripts/ci_zh_patch.py --edition ios26

只重新编译本地化涉及的文件：
  - Applications/EncoreLite.app/EncoreLite 与 Info.plist
  - Library/MobileSubstrate/DynamicLibraries/Encore{Installer,Launch,Store}.dylib
  - usr/bin/encore-patch
其余兼容库、解密助手与说明文件沿用官方 deb 中的预编译产物。
"""
import argparse
import hashlib
import io
import lzma
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tarfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from apple_platform import target_platform  # noqa: E402

TIME = 1797984000
ARCH = 'iphoneos-arm64e'
TWEAKS = 'Library/MobileSubstrate/DynamicLibraries/'
PACKAGE = 'dev.px86.encore-lite'

EDITIONS = {
    'ios17': {
        'tag': 'v0.4.12-ios17.1',
        'asset': 'dev.px86.encore-lite_0.4.12-ios17.1_iphoneos-arm64e.deb',
        'control': 'control-ios17',
        'max_target': '26',
        'spoof26': False,
    },
    'ios26': {
        'tag': 'v0.4.12-ios17.2-ios26',
        'asset': 'dev.px86.encore-lite_0.4.12-ios17.2-ios26_iphoneos-arm64e.deb',
        'control': 'control-ios17-ios26',
        'max_target': '28',
        'spoof26': True,
    },
}

BASE_URL = 'https://github.com/F0rTune233/Encore-Lite-iOS17/releases/download/%s/%s'


def run(*args, env=None):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    print('+', ' '.join(str(a) for a in args), flush=True)
    subprocess.run([str(a) for a in args], check=True, env=merged)


def compile_tweaks(edition, out):
    cfg = EDITIONS[edition]
    os.environ.setdefault('ENCORE_IOS_MIN', '17.0')
    os.environ.setdefault('ENCORE_HOST_IOS', '17')
    flags = ['-O2', '-Wall', '-Werror', '-Wno-missing-field-initializers',
             '-DENCORE_HOST_IOS=17', '-framework', 'Foundation']
    if cfg['spoof26']:
        flags += ['-DENCORE_MAX_TARGET_IOS=28', '-DENCORE_SPOOF_IOS26=1']
    sdk = subprocess.check_output(['xcrun', '--show-sdk-path'], text=True).strip()
    support = sdk + '/System/iOSSupport/'
    uikit = ('-iframework', support + 'System/Library/Frameworks',
             '-isystem', support + 'usr/include', '-framework', 'UIKit')

    def device(sources, name, *extra_flags, entitlements=None, architectures=('arm64',)):
        outdir = out / 'device'
        outdir.mkdir(parents=True, exist_ok=True)
        dst = outdir / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        parts = []
        for architecture in architectures:
            part = dst.with_name(dst.name + '.' + architecture)
            compiler = 'clang++' if any(str(s).endswith(('.cpp', '.mm')) for s in sources) else 'clang'
            run(compiler, '-target', architecture + '-apple-ios17.0-macabi',
                '-isysroot', sdk, '-mcpu=apple-a12', '-fobjc-arc',
                *sources, *flags, *extra_flags, '-o', part)
            target_platform(part, device=True)
            run('strip', '-x', part)
            parts.append(part)
        if len(parts) > 1:
            run('lipo', '-create', *parts, '-output', dst)
        else:
            shutil.copy(parts[0], dst)
        for part in parts:
            part.unlink()
        run('ldid', f'-S{entitlements or ""}', dst)
        return dst

    patcher_sources = [ROOT / 'tweak/patcher' / n for n in
                       ('metallib.cpp', 'fixups.cpp', 'rewrite.cpp', 'exports.cpp', 'main.mm')]
    patcher = device(patcher_sources, 'encore-patch',
                     '-std=c++17', '-DENCORE_JAILBREAK=2',
                     entitlements=ROOT / 'tweak/patcher/entitlements.plist',
                     architectures=('arm64',))
    compiled = {'usr/bin/encore-patch': patcher}
    for folder, name, more in (
        ('installer', 'EncoreInstaller', ()),
        ('launch', 'EncoreLaunch', ()),
        ('store', 'EncoreStore', (*uikit, '-framework', 'QuartzCore')),
    ):
        lib = device([ROOT / 'tweak' / folder / f'{name}.m'], f'arm64e/{name}.dylib',
                     '-dynamiclib', '-install_name', f'/{TWEAKS}{name}.dylib',
                     *more, architectures=('arm64', 'arm64e'))
        compiled[TWEAKS + name + '.dylib'] = lib

    run('bash', ROOT / 'tweak/app/build_app.sh',
        env={'ENCORE_MAX_TARGET_IOS': cfg['max_target'],
             'ENCORE_HOST_IOS': '17', 'ENCORE_IOS_MIN': '17.0'})
    appdir = ROOT / 'build/app/EncoreLite.app'
    for p in sorted(appdir.iterdir()):
        if p.is_file() and not p.name.startswith('._'):
            compiled['Applications/EncoreLite.app/' + p.name] = p
    return compiled


def read_ar(data):
    if not data.startswith(b'!<arch>\n'):
        raise ValueError('not an ar archive')
    pos, members = 8, {}
    while pos + 60 <= len(data):
        header = data[pos:pos + 60]
        name = header[:16].decode().strip()
        size = int(header[48:58].decode().strip())
        pos += 60
        body = data[pos:pos + size]
        if size % 2 and pos + size < len(data):
            pos += 1
        pos += size
        if name.startswith('data.tar'):
            members['data'] = (name, body)
        elif name.startswith('control.tar'):
            members['control'] = (name, body)
        elif name.startswith('debian-binary'):
            members['debian-binary'] = (name, body)
    return members


def extract_tar(body, dst):
    dst.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(body), mode='r:*') as tar:
        for member in tar.getmembers():
            name = member.name.lstrip('./')
            if not name:
                continue
            target = dst / name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
                os.chmod(target, member.mode & 0o777)
            elif member.issym():
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(member.linkname, target)


def make_tar(entries):
    """entries: dict[name -> bytes or None] with modes attached as (bytes, mode)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.GNU_FORMAT) as tar:
        def add(name, data=None, mode=0o755):
            entry = tarfile.TarInfo('./' + name if name else './')
            entry.mtime, entry.uname, entry.gname, entry.mode = TIME, 'root', 'wheel', mode
            entry.type = tarfile.DIRTYPE if data is None else tarfile.REGTYPE
            entry.size = len(data or b'')
            tar.addfile(entry, io.BytesIO(data) if data is not None else None)

        dirs = sorted({'/'.join(n.split('/')[:i]) for n in entries for i in range(n.count('/') + 1)})
        for folder in dirs:
            add(folder)
        for name, (data, mode) in sorted(entries.items()):
            add(name, data, mode)
    return lzma.compress(raw.getvalue(), preset=9)


def host_mode(path, default=0o644):
    return (path.stat().st_mode & 0o777) or default


def package(edition, base_deb, out_dir, compiled):
    cfg = EDITIONS[edition]
    work = out_dir / (edition + '-work')
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    members = read_ar(base_deb.read_bytes())
    extract_tar(members['data'][1], work / 'data')
    extract_tar(members['control'][1], work / 'ctrl')

    root = work / 'data'
    for rel, src in compiled.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(Path(src).read_bytes())
        os.chmod(dst, 0o755 if rel == 'usr/bin/encore-patch' or rel.endswith('.dylib')
                 or dst.name == 'EncoreLite' else 0o644)

    # 更新 md5sums
    sums = []
    for path in sorted(p for p in root.rglob('*') if p.is_file() and not p.is_symlink()):
        rel = path.relative_to(root).as_posix()
        sums.append(f'{hashlib.md5(path.read_bytes()).hexdigest()}  {rel}\n')
    (work / 'ctrl/md5sums').write_text(''.join(sums))

    # 控制文件：使用仓库里的中文版信息
    control = (ROOT / 'tweak/package' / cfg['control']).read_text()
    control = control.replace('@ARCHITECTURE@', ARCH).replace('@ROOT@', '').replace('@STATE@', '/var/lib/encore-lite')
    control = control.rstrip('\n') + '\n'
    size = sum(p.stat().st_size for p in root.rglob('*') if p.is_file()) // 1024
    control += f'Installed-Size: {size}\n'
    (work / 'ctrl/control').write_text(control)
    fields = dict(line.split(': ', 1) for line in control.splitlines() if ': ' in line and line[0] != ' ')

    data_entries = {}
    for path in root.rglob('*'):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            data_entries[rel] = (path.read_bytes(), host_mode(path))
    ctrl_entries = {}
    for path in (p for p in (work / 'ctrl').iterdir() if p.is_file()):
        ctrl_entries[path.name] = (path.read_bytes(), host_mode(path))

    data_tar = make_tar({k: v for k, v in data_entries.items() if not k.startswith('._')})
    ctrl_tar = make_tar(ctrl_entries)
    deb = b'!<arch>\n'
    for name, data in (('debian-binary', b'2.0\n'),
                       ('control.tar.xz', ctrl_tar),
                       ('data.tar.xz', data_tar)):
        deb += ('%-16s%-12d%-6d%-6d%-8s%-10d`\n' % (name, TIME, 0, 0, '100644', len(data))).encode()
        deb += data + b'\n' * (len(data) % 2)

    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{fields['Package']}_{fields['Version']}_{fields['Architecture']}.deb"
    out.write_bytes(deb)
    return out, control


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--edition', choices=sorted(EDITIONS), required=True)
    ap.add_argument('--out-dir', type=Path, default=ROOT / 'build/zh')
    ap.add_argument('--base-deb', type=Path)
    args = ap.parse_args()
    cfg = EDITIONS[args.edition]

    base_deb = args.base_deb
    if not base_deb:
        base_deb = args.out_dir / (args.edition + '-base.deb')
        base_deb.parent.mkdir(parents=True, exist_ok=True)
        url = BASE_URL % (cfg['tag'], cfg['asset'])
        run('curl', '-fSL', '--retry', '3', '--max-time', '300', '-o', base_deb, url)

    build_dir = args.out_dir / (args.edition + '-build')
    compiled = compile_tweaks(args.edition, build_dir)
    out, control = package(args.edition, base_deb, args.out_dir, compiled)

    # 校验：控制信息与包内文件
    check = read_ar(out.read_bytes())
    verify_root = args.out_dir / (args.edition + '-verify')
    if verify_root.exists():
        shutil.rmtree(verify_root)
    extract_tar(check['control'][1], verify_root / 'ctrl')
    extract_tar(check['data'][1], verify_root / 'data')
    for rel in compiled:
        assert (verify_root / 'data' / rel).is_file(), 'missing ' + rel
    plistlib.loads((verify_root / 'data/Applications/EncoreLite.app/Info.plist').read_bytes())
    print(f'BUILT {out} ({out.stat().st_size} bytes)')
    print(control)


if __name__ == '__main__':
    main()
