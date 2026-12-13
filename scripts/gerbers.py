"""Gerber and drill file writer."""
import os
import subprocess
import zipfile

from kicad_paths import KICAD_CLI

LAYERS = 'F.Cu,In1.Cu,In2.Cu,B.Cu,F.Paste,B.Paste,F.SilkS,B.SilkS,F.Mask,B.Mask,Edge.Cuts'


def cli(*args):
    subprocess.run([KICAD_CLI] + list(args), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def gerbers(pcb, zip_path, tmp, commit):
    """Write pcb's Gerbers and drill files to tmp/gerbers/ and a zip of them to zip_path. Return the file names.
    The silkscreen's ${COMMIT} is set to commit."""
    d = os.path.join(tmp, 'gerbers')
    os.makedirs(d)
    cli('pcb', 'export', 'gerbers', '--layers', LAYERS, '--no-x2', '--subtract-soldermask', '-D', 'COMMIT=' + commit,
        '-o', d + '/', str(pcb))
    cli('pcb', 'export', 'drill', '--format', 'excellon', '--excellon-units', 'mm', '--excellon-zeros-format', 'decimal',
        '--excellon-oval-format', 'alternate', '--excellon-separate-th', '-o', d + '/', str(pcb))
    names = sorted(os.listdir(d))
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(os.path.join(d, n), n)
    return names
