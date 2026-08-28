# OpenFGA Tutorial: New System Installation

This guide installs the project on a new Windows machine. It supports an offline target system by preparing the Python wheel, dependency wheels, Docker images, and optional OpenFGA CLI on a machine with internet access first.

## 1. Understand the packages

There are two different OpenFGA components:

- `openfga-sdk` is a Python package and is included in the Python wheel dependencies.
- `fga` is the separate OpenFGA CLI executable. It is required only when the initializer receives a `.fga` model file and must transform it to JSON.

The Python `.whl` file cannot contain the platform-specific `fga` executable. For a CLI-free installation, prepare a `.json` model and pass that file to the initializer.

## 2. Prepare an installation bundle

Perform these steps on a machine with internet access. Use Python 3.12 or newer.

From the repository root:

```powershell
cd D:\OWNProject\OpenFGA_tutorial\openfga_repo
cd fga_example

# Create or activate a packaging environment.
py -3.12 -m venv .build-venv
.\.build-venv\Scripts\Activate.ps1

# Install the wheel builder and download all runtime dependencies.
python -m pip install build
python -m pip download -r requirements.txt -d wheelhouse

# Build the application wheel.
python -m build --wheel
```

The bundle should now contain:

```text
fga_example\dist\fga_example-0.1.0-py3-none-any.whl
fga_example\wheelhouse\*.whl
```

Copy these items to the new system, together with the repository files:

- `dist\`
- `wheelhouse\`
- `fresh_openfga\`
- `fga_example\versions\`
- `fga_example\.env.example`
- `fga_example\docker-compose.yml`
- `fga_example\default.conf`
- `fga_example\Dockerfile` (only needed for building the application image)

Do not copy `.venv`, `.build-venv`, or database files unless you intentionally want to migrate their existing state.

## 3. Install Python on the new system

Install Python 3.12 or newer before transferring the bundle. Confirm it is available:

```powershell
py -3.12 --version
```

If `py` is unavailable, use `python --version`. The project requires Python `>=3.12`.

## 4. Create the new virtual environment

Open PowerShell in the repository root on the new system:

```powershell
cd D:\path\to\openfga_repo
cd fga_example
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks activation, activation is optional. The remaining commands use the interpreter directly. Alternatively, enable scripts for the current user according to your organization policy.

## 5. Install completely offline

Use `--no-index` to prevent pip from contacting PyPI. The `--find-links` directory must contain every dependency wheel downloaded in step 2.

```powershell
python -m pip install --no-index --find-links .\wheelhouse .\dist\fga_example-0.1.0-py3-none-any.whl
```

If the wheel filename has a different version, use the actual filename shown by:

```powershell
Get-ChildItem .\dist\*.whl
```

Verify the Python installation:

```powershell
python -c "import asyncpg, openfga_sdk, redis; print('Python dependencies OK')"
fga-example --version
```

Important: use `pip install -r requirements.txt` when installing from a requirements file. Do not use `pip install .\requirements.txt`; without `-r`, pip interprets the file as a package path.

## 6. Configure environment variables

The `fresh_openfga\init_fga_v2.py` script loads `.env` from the `fresh_openfga` directory. Create that file there:

```powershell
Copy-Item .\.env.example .\fresh_openfga\.env
notepad .\fresh_openfga\.env
```

Set values appropriate for the new system. The initializer requires:

```text
FGA_API_URL=http://localhost:8080
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
POSTGRES_DB=OPENFGAROLE_db
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0
FGA_STORE_NAME=sastasundar
```

`FGA_STORE_ID` is optional. Set it only when reusing an existing OpenFGA store. Keep secrets out of source control.

## 7. Make OpenFGA, PostgreSQL, and Redis available

The included `docker-compose.yml` starts OpenFGA, but its current configuration expects PostgreSQL at `host.docker.internal:5432`. Ensure PostgreSQL and Redis are already running on the new system and that their ports and credentials match `.env`.

If Docker images must also be transferred offline, prepare them on the internet-connected machine:

```powershell
docker pull openfga/openfga:v1.9.5
docker pull openfga/openfga:latest
docker pull nginx
docker save -o openfga-images.tar openfga/openfga:v1.9.5 openfga/openfga:latest nginx
```

Copy `openfga-images.tar` to the new system and load it:

```powershell
docker load -i .\openfga-images.tar
```

Then start the local services from `fga_example`:

```powershell
docker compose up -d
```

Check service status and the OpenFGA API:

```powershell
docker compose ps
Invoke-WebRequest http://localhost:8080/healthz
```

The Docker image and database configuration must agree. If PostgreSQL or Redis run in different containers or on another host, update both `docker-compose.yml` and `.env` accordingly.

## 8. Run the initializer without the CLI

The current script defaults to the DSL model:

```powershell
python ..\fresh_openfga\init_fga_v2.py
```

That command requires `fga.exe` on PATH because it transforms `model.fga` to JSON. To avoid installing the CLI, use a pre-generated JSON model:

```powershell
python ..\fresh_openfga\init_fga_v2.py --model ..\fresh_openfga\versions\model_v2.json
```

Use the JSON file that matches the model version you intend to deploy. The script then connects to OpenFGA, PostgreSQL, and Redis, so all three services must be available first.

## 9. Optional: install the OpenFGA CLI offline

If you need to edit or deploy `.fga` files directly, download the Windows `fga.exe` release on an internet-connected machine. Copy it to the new system, for example:

```text
C:\Tools\OpenFGA\fga.exe
```

Add `C:\Tools\OpenFGA` to the system or user PATH, open a new PowerShell window, and verify:

```powershell
fga version
```

Then the DSL-based initializer command can be used:

```powershell
python ..\fresh_openfga\init_fga_v2.py --model ..\fresh_openfga\versions\model_v2.fga
```

The CLI executable must match the target operating system and CPU architecture. A Windows executable cannot be used on Linux.

## 10. Common problems

### `ModuleNotFoundError: No module named 'asyncpg'`

The package was installed into a different Python environment, or dependencies were not installed from the wheelhouse. Activate the correct environment and run:

```powershell
.\.venv\Scripts\python.exe -m pip install --no-index --find-links .\wheelhouse .\dist\fga_example-0.1.0-py3-none-any.whl
.\.venv\Scripts\python.exe -c "import asyncpg; print(asyncpg.__version__)"
```

### `No matching distribution found`

A required wheel is missing from `wheelhouse`, or the wheel was downloaded for a different Python version or architecture. Re-run `pip download` on an internet-connected machine using Python 3.12 and copy the complete `wheelhouse` directory.

### `fga CLI was not found on PATH`

Use a `.json` model with `--model`, or install the matching offline `fga.exe` and add its directory to PATH.

### Connection errors

Confirm these endpoints independently:

```powershell
Invoke-WebRequest http://localhost:8080/healthz
Test-NetConnection localhost -Port 5432
Test-NetConnection localhost -Port 6379
```

Also verify the values in `fresh_openfga\.env` and the PostgreSQL database name.

## 11. Stop the services

```powershell
cd fga_example
docker compose down
```

This stops containers but keeps their persistent data unless volumes are explicitly removed.
