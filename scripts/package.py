"""Package exactly the current committed tree, never runtime state or credentials."""
import hashlib
from pathlib import Path
import subprocess

root=Path(__file__).resolve().parents[1]
version=(root/'VERSION').read_text().strip()
if subprocess.check_output(['git','status','--porcelain'],cwd=root).strip():
    raise SystemExit('Commit the intended source tree before packaging.')
out=root/'dist'; out.mkdir(exist_ok=True)
name='forge-sync-'+version
target=out/(name+'.zip')
subprocess.run(['git','archive','--format=zip','--prefix='+name+'/',
                '--output='+str(target),'HEAD'],cwd=root,check=True)
digest=hashlib.sha256(target.read_bytes()).hexdigest()
(out/'SHA256SUMS').write_text(digest+'  '+target.name+'\n',encoding='ascii')
print(target)
print(digest)
