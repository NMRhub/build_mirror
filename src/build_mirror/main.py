#!/usr/bin/env python3
import argparse
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml
from nmrboxdata.debfile import DebFile

from build_mirror import build_mirror_logger

_MIRROR_EXE = str(Path(sys.executable).parent / 'apt-mirror')

_KEY_SUFFIXES = {'.gpg', '.asc', '.key'}


def _parse_sources_list(filepath: str) -> list[str]:
    deb_lines = []
    with open(filepath) as f:
        for line in f:
            line = line.strip()
            if line.startswith('deb '):
                deb_lines.append(line)
    return deb_lines


def _parse_deb822(content: str) -> tuple[list[str], str | None]:
    """Parse DEB822 .sources format.
    Returns (deb_lines, inline_key_or_None).
    Inline key is the PGP block from a Signed-By: continuation value.
    """
    deb_lines = []
    inline_key = None

    for stanza in content.strip().split('\n\n'):
        if not stanza.strip():
            continue
        fields: dict[str, str] = {}
        signed_by_lines: list[str] = []
        current_key = None

        for line in stanza.split('\n'):
            if line.startswith((' ', '\t')):
                if current_key == 'Signed-By':
                    stripped = line[1:]
                    signed_by_lines.append('' if stripped == '.' else stripped)
                continue
            current_key = None
            if ':' not in line:
                continue
            k, _, v = line.partition(':')
            k = k.strip()
            fields[k] = v.strip()
            current_key = k

        if signed_by_lines:
            inline_key = '\n'.join(signed_by_lines)

        if 'deb' not in fields.get('Types', '').split():
            continue
        uris = fields.get('URIs', '').split()
        suites = fields.get('Suites', '').split()
        components = fields.get('Components', '').split()
        for uri in uris:
            for suite in suites:
                suffix = (' ' + ' '.join(components)) if components else ''
                deb_lines.append(f'deb {uri} {suite}{suffix}')

    return deb_lines, inline_key


def _rewrite_signed_by(line: str, keys_dir: Path, extracted: set[str]) -> str:
    """Replace signed-by=<path> with keys_dir/<basename> for extracted keys."""
    def replace(m: re.Match) -> str:
        name = Path(m.group(1)).name
        return f'signed-by={keys_dir}/{name}' if name in extracted else m.group(0)
    return re.sub(r'signed-by=([^,\]\s]+)', replace, line)


def _sources_from_deb(deb_path: Path, keys_dir: Path | None) -> list[str]:
    deb_lines = []
    with DebFile(str(deb_path)) as deb:
        extracted_key_names: set[str] = set()

        if keys_dir:
            keys_dir.mkdir(parents=True, exist_ok=True)
            for filepath in deb.files:
                p = Path(filepath)
                if p.suffix in _KEY_SUFFIXES:
                    content = deb.datatarfile.extractfile('.' + filepath).read()
                    (keys_dir / p.name).write_bytes(content)
                    extracted_key_names.add(p.name)

        for filepath in sorted(deb.files):
            if not filepath.startswith('/etc/apt/sources.list.d/'):
                continue
            raw = deb.datatarfile.extractfile('.' + filepath).read().decode()
            p = Path(filepath)
            if p.suffix == '.list':
                for line in raw.splitlines():
                    line = line.strip()
                    if line.startswith('deb '):
                        if keys_dir and extracted_key_names:
                            line = _rewrite_signed_by(line, keys_dir, extracted_key_names)
                        deb_lines.append(line)
            elif p.suffix == '.sources':
                lines, inline_key = _parse_deb822(raw)
                if keys_dir and inline_key:
                    key_file = keys_dir / f'{p.stem}.asc'
                    key_file.write_text(inline_key)
                    lines = [
                        f'deb [signed-by={key_file}] {l[4:]}' if l.startswith('deb ') else l
                        for l in lines
                    ]
                deb_lines.extend(lines)

    return deb_lines


def configure_mirror(config: dict) -> None:
    for name, entry in config.items():
        sources_path = entry.get('sources')
        deb_files_dir = entry.get('deb files')
        destination = entry.get('destination')
        keys_str = entry.get('keys')
        keys_dir = Path(keys_str) if keys_str else None

        deb_lines: list[str] = []

        if sources_path:
            p = Path(sources_path)
            if p.exists():
                deb_lines.extend(_parse_sources_list(sources_path))
            else:
                build_mirror_logger.warning(f'{name}: sources file {sources_path} not found')

        if deb_files_dir:
            d = Path(deb_files_dir)
            if d.is_dir():
                for deb_file in sorted(d.glob('*.deb')):
                    deb_lines.extend(_sources_from_deb(deb_file, keys_dir))
            else:
                build_mirror_logger.warning(f'{name}: deb files directory {deb_files_dir} not found')

        seen: set[str] = set()
        unique_lines = [l for l in deb_lines if not (l in seen or seen.add(l))]

        list_path = entry.get('list')
        if not list_path:
            build_mirror_logger.warning(f'{name}: no list path configured, skipping')
            continue
        output_path = Path(list_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, 'w') as f:
            f.write(f'set base_path {destination}\n\n')
            f.write('\n'.join(unique_lines))
            f.write('\n')

        print(f'Generated {output_path}')

def run_mirror(config: dict) -> None:
    for name, entry in config.items():
        list_path = entry.get('list')
        if not list_path:
            build_mirror_logger.warning(f'{name}: no list path configured, skipping')
            continue
        print(f'Running {_MIRROR_EXE} for {name}')
        loglevel = logging.getLevelName(build_mirror_logger.getEffectiveLevel())
        result = subprocess.run([_MIRROR_EXE, list_path], env={**os.environ, 'APT_MIRROR_LOGLEVEL': loglevel})
        if result.returncode != 0:
            build_mirror_logger.warning(f'{name}: {_MIRROR_EXE} exited with status {result.returncode}')


def main():
    logging.basicConfig()
    parser = argparse.ArgumentParser(formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('-l', '--loglevel', default='WARN', help="Python logging level")
    parser.add_argument('yaml', help="configuration file")

    args = parser.parse_args()
    build_mirror_logger.setLevel(getattr(logging, args.loglevel))
    with open(args.yaml) as f:
        config = yaml.safe_load(f)

    configure_mirror(config)
    run_mirror(config)


if __name__ == "__main__":
    main()
