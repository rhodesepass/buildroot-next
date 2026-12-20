"""Use the real Buildroot font recipe, fontTools and a patched DRM source tree."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

board = Path(__file__).resolve().parents[1]
package = board.parents[2] / 'package'
fonts, drm = (Path(s).resolve() for s in sys.argv[1:3])


def run(*args, **opts):
    return subprocess.run(args, check=True, **opts)


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    source = tmp / 'fonts'
    source.mkdir()
    (source / 'original').mkdir()
    for file in ('roles.conf', 'gen_consumers.sh', 'subset_fonts.py'):
        shutil.copy2(fonts / file, source)
    roles = source / 'roles.conf'
    names = {}
    for line in roles.read_text().splitlines():
        fields = line.split('#')[0].split()
        if fields:
            role, name, strategy = fields
            names[role] = name
            (source / 'original' / name).symlink_to(fonts / 'original' / name)
    (tmp / 'charset').write_text('字体\n')
    (tmp / 'icons').write_text('F294\n')
    (tmp / 'extra').write_text('日本語\n')
    (tmp / 'Makefile').write_text(f"""
TOPDIR := {tmp}
EPASS_FONTS_PKGDIR := {package}/epass-fonts
EPASS_FONTS_DIR := {source}
EPASS_FONTS_TARGET_BUILD := fonts/.stamp_built
EPASS_FONTS_TARGET_INSTALL_STAGING := fonts/.stamp_staging_installed
EPASS_FONTS_TARGET_INSTALL_TARGET := fonts/.stamp_target_installed
BR2_PACKAGE_EPASS_FONTS := y
BR2_PACKAGE_EPASS_FONTS_CHARSET_FILES := charset
BR2_PACKAGE_EPASS_FONTS_ICONS_FILE := icons
override EPASS_FONTS_BODY_EXTRA := {tmp}/extra
HOST_DIR := {Path(sys.executable).resolve().parents[1]}
STAGING_DIR := {tmp}/staging
TARGET_DIR := {tmp}/target
INSTALL := install
qstrip = $(strip $(1))
include {package}/epass-fonts/epass-fonts.mk
$(EPASS_FONTS_TARGET_BUILD):
	$(EPASS_FONTS_BUILD_CMDS)
	touch $@
$(EPASS_FONTS_TARGET_INSTALL_STAGING): $(EPASS_FONTS_TARGET_BUILD)
	$(EPASS_FONTS_INSTALL_STAGING_CMDS)
	touch $@
$(EPASS_FONTS_TARGET_INSTALL_TARGET): $(EPASS_FONTS_TARGET_INSTALL_STAGING)
	$(EPASS_FONTS_INSTALL_TARGET_CMDS)
	touch $@
""")
    target = tmp / 'target/usr/share/fonts/epass'
    make = ['make', '-j4', '--silent', 'fonts/.stamp_target_installed']

    def check_stale(expected):
        result = subprocess.run(make + ['-q'], cwd=tmp)
        assert result.returncode == int(expected), result

    run(*make, cwd=tmp)
    check_stale(False)
    for name in ['charset', 'icons', 'extra', 'fonts/roles.conf', 'fonts/gen_consumers.sh',
                 'fonts/subset_fonts.py']:
        path = tmp / name
        saved = path.stat()
        stamp = (source / '.stamp_built').stat().st_mtime_ns
        os.utime(path, ns=(stamp, stamp + 1_000_000_000))
        check_stale(True)
        os.utime(path, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        check_stale(False)
        print('rebuild triggered by', name, flush=True)

    text = roles.read_text()
    for role, name in names.items():
        text = text.replace(name, role + '.otf')
        (source / 'original' / (role + '.otf')).symlink_to(fonts / 'original' / name)
    roles.write_text(text)
    (tmp / 'charset').write_text('字体书签\n')
    check_stale(True)
    run(*make, cwd=tmp)
    check_stale(False)
    expected = {key + '.otf' for key in names}
    for path in (target, source / 'out'):
        assert {f.name for f in path.glob('*.otf')} == expected
    from fontTools.ttLib import TTFont
    with TTFont(target / 'body.otf') as body, TTFont(target / 'icon.otf') as icon:
        assert ord('签') in body.getBestCmap() and 0xF294 in icon.getBestCmap()
    # An obsolete file in the same directory must not override a configured role.
    (target / names['body']).touch()
    cmake = (drm / 'CMakeLists.txt').read_text()
    start = cmake.index('  if(EPASS_FONTS_DIR)')
    end = cmake.index('  target_compile_options(', start)
    (tmp / 'CMakeLists.txt').write_text('''
cmake_minimum_required(VERSION 3.16)
project(font_test C)
find_package(PkgConfig REQUIRED)
pkg_get_variable(EPASS_FONTS_DIR epass-fonts fontsdir)
set(name paths)
add_executable(paths paths.c)
''' + cmake[start:end])
    registry = (drm / 'src/ui/font_registry.c').read_text()
    (tmp / 'paths.c').write_text('''
#include <stdio.h>
typedef int lv_freetype_font_style_t;
enum { FONT_BODY, FONT_TITLE, FONT_DISPLAY, FONT_ICON, FONT_ROLE_COUNT };
#define LV_FREETYPE_FONT_STYLE_NORMAL 0
''' + registry[registry.index('typedef struct {'):registry.index('#define FONT_CACHE_MAX')] + '''
int main(void)
{
    char path[256];
    for (int i = 0; i < FONT_ROLE_COUNT; i++) {
        resolve_font_path(s_faces + i, path, sizeof(path));
        puts(path);
    }
    return 0;
}
''')
    env = dict(os.environ, PKG_CONFIG_LIBDIR=str(tmp / 'staging/usr/lib/pkgconfig'),
               PKG_CONFIG_PATH='', PKG_CONFIG_SYSROOT_DIR='')
    run('cmake', '-S', tmp, '-B', tmp / 'build', env=env)
    run('cmake', '--build', tmp / 'build', '-j4')
    paths = run(tmp / 'build/paths', capture_output=True, text=True).stdout.splitlines()
    for role, path in zip(('body', 'title', 'display', 'icon'), paths, strict=True):
        assert path == '/usr/share/fonts/epass/' + role + '.otf', path
        assert path == run(tmp / 'target/usr/bin/epass-font', role,
                           capture_output=True, text=True).stdout.strip()
    print('new roles and glyphs verified', paths)
