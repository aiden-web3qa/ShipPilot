@echo off
setlocal
cd /d "%~dp0.."
call prepare.cmd
if errorlevel 1 exit /b 1
"%P1_PY%" -m edge.verify docs/evidence30/delivery/outbound --keys docs/evidence30/delivery/public-keys.json --tenant DEMO
if errorlevel 1 exit /b 1
"%P1_PY%" -m edge.verify docs/evidence30/delivery/return --keys docs/evidence30/delivery/public-keys.json --tenant DEMO
if errorlevel 1 exit /b 1
"%P1_PY%" -c "from pathlib import Path; from worker.bundle import verify; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey; p=Path('docs/evidence30/phase30'); m=verify((p/'internal.zip').read_bytes(),Ed25519PublicKey.from_public_bytes(bytes.fromhex((p/'export-public-key.hex').read_text('ascii')))); print('Internal package verified',len(m['files']))"
if errorlevel 1 exit /b 1
"%P1_PY%" -m lab --smoke
exit /b %errorlevel%
