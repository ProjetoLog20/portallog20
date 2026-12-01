"""Camada fina sobre a linha de comando `docker`.

Usar a CLI (em vez do SDK Python) evita dependencias extras e funciona igual no
Windows, Linux e macOS: basta o Docker Desktop/Engine estar instalado.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

_WINDOWS_FALLBACKS = [
    r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
    r"C:\ProgramData\DockerDesktop\version-bin\docker.exe",
]


class DockerError(RuntimeError):
    """Falha ao executar um comando docker."""


def docker_bin() -> str:
    found = shutil.which("docker")
    if found:
        return found
    for candidate in _WINDOWS_FALLBACKS:
        if Path(candidate).exists():
            return candidate
    raise DockerError(
        "Comando 'docker' nao encontrado. Instale o Docker Desktop ou adicione-o ao PATH."
    )


def _run(args: list[str], timeout: float = 60, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    try:
        return subprocess.run(
            [docker_bin(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=full_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise DockerError(f"Tempo esgotado executando: docker {' '.join(args[:2])}") from exc


def _check(result: subprocess.CompletedProcess, what: str) -> str:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise DockerError(f"{what}: {detail or 'erro desconhecido'}")
    return result.stdout


@dataclass
class DockerStatus:
    ok: bool
    versao: str | None = None
    erro: str | None = None


def status() -> DockerStatus:
    try:
        result = _run(["version", "--format", "{{.Server.Version}}"], timeout=15)
    except DockerError as exc:
        return DockerStatus(ok=False, erro=str(exc))
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        msg = detail[-1] if detail else "Docker nao respondeu"
        return DockerStatus(ok=False, erro=f"O Docker nao esta rodando. Abra o Docker Desktop. ({msg})")
    return DockerStatus(ok=True, versao=result.stdout.strip())


def image_exists(image: str) -> bool:
    return _run(["image", "inspect", image], timeout=30).returncode == 0


def container_inspect(name: str) -> dict | None:
    result = _run(["container", "inspect", name], timeout=30)
    if result.returncode != 0:
        return None
    data = json.loads(result.stdout or "[]")
    return data[0] if data else None


def stream(args: list[str], on_line: Callable[[str], None], env: dict[str, str] | None = None,
           timeout: float | None = None) -> int:
    """Executa um comando longo (ex.: build) repassando cada linha de saida.

    Passado o `timeout` (segundos), o processo e encerrado: a operacao falha em vez de deixar a
    solucao "ocupada" para sempre, sem nenhum botao na tela."""
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.Popen(
        [docker_bin(), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=full_env,
        # Grupo proprio: no tempo esgotado, encerra o comando e o que ele tiver aberto.
        start_new_session=bool(timeout) and os.name == "posix",
    )
    assert proc.stdout is not None
    esgotado = threading.Event()

    def encerrar() -> None:
        esgotado.set()
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass

    vigia = threading.Timer(timeout, encerrar) if timeout else None
    if vigia:
        vigia.daemon = True
        vigia.start()
    try:
        for line in proc.stdout:
            on_line(line.rstrip("\n"))
        codigo = proc.wait()
    finally:
        if vigia:
            vigia.cancel()
    if esgotado.is_set():
        raise DockerError(f"Tempo esgotado ({int(timeout // 60)} min): a operação foi interrompida.")
    return codigo


# Uma construcao travada (ex.: instalacao de pacotes esperando a rede) deixaria a solucao "ocupada"
# para sempre. Passado este tempo, o build e interrompido e a operacao falha com aviso.
TEMPO_MAX_BUILD = 60 * 60


def build(context: Path, dockerfile: Path, image: str, on_line: Callable[[str], None],
          contextos: dict[str, Path] | None = None, build_args: dict[str, str] | None = None) -> None:
    """`contextos`: contextos extras do BuildKit (COPY --from=<nome> no Dockerfile).
    `build_args`: valores para a construcao. Vao pelo ambiente do processo (`--build-arg NOME` sem
    valor), para nao aparecerem na linha de comando nem no log."""
    extras = [a for nome, pasta in (contextos or {}).items() for a in ("--build-context", f"{nome}={pasta}")]
    for nome in build_args or {}:
        extras += ["--build-arg", nome]
    code = stream(
        ["build", "--progress=plain", "-t", image, "-f", str(dockerfile), *extras, str(context)],
        on_line,
        env={"DOCKER_BUILDKIT": "1", **(build_args or {})},
        timeout=TEMPO_MAX_BUILD,
    )
    if code != 0:
        raise DockerError(f"docker build terminou com codigo {code}")


def run_container(
    *,
    name: str,
    image: str,
    host_port: int,
    container_port: int,
    bind: str = "127.0.0.1",
    publicar: bool = True,
    rede: str = "",
    env: dict[str, str],
    volumes: dict[str, str],
    labels: dict[str, str],
    memoria_mb: int = 0,
    cpus: float = 0,
    processos: int = 0,
) -> str:
    """Cria e inicia o container.

    As variaveis de ambiente sao passadas como `-e NOME` (sem valor) e lidas do
    ambiente do processo docker, para que segredos nao aparecam na linha de comando.

    Com `rede`, o container entra nessa rede do Docker e e alcancado pelo nome; com
    `publicar=False`, nenhuma porta fica aberta na maquina (so o proxy na mesma rede chega nele).
    """
    args = [
        "run", "-d",
        "--name", name,
        "--restart", "unless-stopped",
    ]
    if memoria_mb:
        # Sem swap extra: ao passar do limite, o sistema e reiniciado em vez de deixar a VM lenta.
        args += ["--memory", f"{memoria_mb}m", "--memory-swap", f"{memoria_mb}m"]
    if cpus:
        args += ["--cpus", f"{cpus:g}"]
    if processos:
        args += ["--pids-limit", str(processos)]
    if publicar:
        args += ["-p", f"{bind}:{host_port}:{container_port}"]
    if rede:
        args += ["--network", rede, "--network-alias", name]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    for key in env:
        args += ["-e", key]
    for volume, target in volumes.items():
        args += ["-v", f"{volume}:{target}"]
    args.append(image)
    return _check(_run(args, timeout=120, env=env), "Falha ao iniciar o container").strip()


def run_once(
    *,
    name: str,
    image: str,
    comando: list[str],
    on_line: Callable[[str], None],
    rede: str = "",
    env: dict[str, str],
    volumes: dict[str, str],
    memoria_mb: int = 0,
    cpus: float = 0,
    timeout: float = 1800,
) -> int:
    """Roda `comando` uma vez num container temporario (apagado no fim) e devolve o codigo de saida.

    O primeiro item vira o --entrypoint (o da imagem, que normalmente sobe o servidor, nao roda);
    os demais sao os argumentos. Mesmo ambiente (-e NOME, valores pelo ambiente do processo),
    rede e volumes do container normal. Passado o `timeout`, o container e parado.
    """
    remove(name)
    args = ["run", "--rm", "--name", name, "--entrypoint", comando[0]]
    if memoria_mb:
        args += ["--memory", f"{memoria_mb}m", "--memory-swap", f"{memoria_mb}m"]
    if cpus:
        args += ["--cpus", f"{cpus:g}"]
    if rede:
        args += ["--network", rede]
    for key in env:
        args += ["-e", key]
    for volume, target in volumes.items():
        args += ["-v", f"{volume}:{target}"]
    args += [image, *comando[1:]]
    full_env = os.environ.copy()
    full_env.update(env)
    proc = subprocess.Popen([docker_bin(), *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", env=full_env)
    vigia = threading.Timer(timeout, lambda: _run(["stop", "-t", "5", name], timeout=60))
    vigia.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            on_line(line.rstrip("\n"))
        return proc.wait()
    finally:
        vigia.cancel()


def stop(name: str, timeout: int = 30) -> None:
    _check(_run(["stop", "-t", str(timeout), name], timeout=timeout + 30), "Falha ao parar o container")


def remove_image(image: str) -> bool:
    """Apaga a imagem (sem forcar). False se nao deu (ex.: usada por outro container); sem imagem = True."""
    if not image_exists(image):
        return True
    return _run(["image", "rm", image], timeout=120).returncode == 0


def remove(name: str) -> None:
    result = _run(["rm", "-f", name], timeout=60)
    if result.returncode != 0 and "No such container" not in (result.stderr or ""):
        _check(result, "Falha ao remover o container")


def executar_em(container: str, args: list[str], timeout: float = 60) -> tuple[bool, str]:
    """docker exec: roda um comando dentro de um container. Devolve (ok, saida)."""
    resultado = _run(["exec", container, *args], timeout=timeout)
    saida = "\n".join(p for p in (resultado.stdout, resultado.stderr) if p).strip()
    return resultado.returncode == 0, saida


def logs(name: str, tail: int = 300) -> str:
    # stream() junta stdout e stderr do container na ordem em que foram escritos.
    lines: list[str] = []
    code = stream(["logs", "--tail", str(tail), name], lines.append)
    return "\n".join(lines) if code == 0 else ""


def remove_volumes(volumes: Iterable[str]) -> None:
    for volume in volumes:
        result = _run(["volume", "rm", "-f", volume], timeout=60)
        if result.returncode != 0:
            _check(result, f"Falha ao remover o volume {volume}")


def para_arquivo(args: list[str], destino: Path, env: dict[str, str] | None = None, timeout: float = 3600) -> None:
    """Roda `docker <args>` gravando a saida (binaria) direto num arquivo, sem passar pela memoria.

    Usado pelo backup (pg_dump, tar de volumes). `env` entra no ambiente do processo docker:
    com `-e NOME` nos args, o valor chega ao container sem aparecer na linha de comando.
    """
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    with open(destino, "wb") as saida:
        try:
            proc = subprocess.run([docker_bin(), *args], stdout=saida, stderr=subprocess.PIPE,
                                  timeout=timeout, env=full_env)
        except subprocess.TimeoutExpired as exc:
            raise DockerError(f"Tempo esgotado executando: docker {' '.join(args[:3])}") from exc
    if proc.returncode != 0:
        detalhe = proc.stderr.decode("utf-8", "replace").strip()
        raise DockerError(detalhe[-800:] or f"docker terminou com codigo {proc.returncode}")


def de_arquivo(args: list[str], origem: Path, env: dict[str, str] | None = None, timeout: float = 3600) -> str:
    """Roda `docker <args>` lendo a entrada de um arquivo (pg_restore, tar -x). Devolve a saida."""
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    with open(origem, "rb") as entrada:
        try:
            proc = subprocess.run([docker_bin(), *args], stdin=entrada, capture_output=True,
                                  timeout=timeout, env=full_env)
        except subprocess.TimeoutExpired as exc:
            raise DockerError(f"Tempo esgotado executando: docker {' '.join(args[:3])}") from exc
    saida = "\n".join(p.decode("utf-8", "replace") for p in (proc.stdout, proc.stderr) if p).strip()
    if proc.returncode != 0:
        raise DockerError(saida[-800:] or f"docker terminou com codigo {proc.returncode}")
    return saida


def volume_existe(nome: str) -> bool:
    return _run(["volume", "inspect", nome], timeout=30).returncode == 0


def atualizar_limites(nome: str, memoria_mb: int, cpus: float) -> None:
    """Muda os limites de um container em execucao, sem reiniciar (docker update)."""
    args = ["update"]
    if memoria_mb:
        args += ["--memory", f"{memoria_mb}m", "--memory-swap", f"{memoria_mb}m"]
    args += ["--cpus", f"{cpus:g}" if cpus else "0"]
    _check(_run([*args, nome], timeout=60), "Falha ao mudar os limites")


def estatisticas() -> list[dict]:
    """docker stats de todos os containers em execucao (uma amostra, ~2 s)."""
    r = _run(["stats", "--no-stream", "--format", "{{json .}}"], timeout=60)
    if r.returncode != 0:
        raise DockerError((r.stderr or r.stdout).strip()[-400:] or "docker stats falhou")
    lista = []
    for linha in r.stdout.splitlines():
        try:
            lista.append(json.loads(linha))
        except ValueError:
            continue
    return lista


def listar_json(args: list[str], timeout: float = 60) -> list[dict]:
    """Roda um comando docker com --format '{{json .}}' e devolve uma lista de dicts."""
    r = _run([*args, "--format", "{{json .}}"], timeout=timeout)
    if r.returncode != 0:
        raise DockerError((r.stderr or r.stdout).strip()[-400:] or f"docker {args[0]} falhou")
    lista = []
    for linha in r.stdout.splitlines():
        try:
            lista.append(json.loads(linha))
        except ValueError:
            continue
    return lista


def rodar(args: list[str], timeout: float = 600) -> str:
    """docker <args>; devolve a saida ou levanta DockerError."""
    return _check(_run(args, timeout=timeout), f"Falha em docker {args[0]}")


def com_args(dockerfile: Path, nomes: list[str], destino: Path) -> Path:
    """Copia do Dockerfile com `ARG <nome>` logo depois de cada FROM (sem isso o docker build
    ignora o --build-arg). Copia junto o .dockerignore que valia para o original. Devolve o caminho."""
    destino.mkdir(parents=True, exist_ok=True)
    linhas = []
    for linha in dockerfile.read_text(encoding="utf-8").splitlines():
        linhas.append(linha)
        if re.match(r"^\s*FROM\s", linha, re.I):
            linhas += [f"ARG {n}" for n in nomes]
    novo = destino / "Dockerfile"
    novo.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    ignore = dockerfile.with_name(dockerfile.name + ".dockerignore")
    copia_ignore = destino / "Dockerfile.dockerignore"
    if ignore.is_file():
        copia_ignore.write_text(ignore.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        copia_ignore.unlink(missing_ok=True)
    return novo
