import logging
import os
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import docker
from rq import get_current_job
from rq.timeouts import JobTimeoutException

from jihanki.pipeline import Pipeline
from jihanki.pipeline.output import NoArtifactsError

logging.basicConfig(level=logging.DEBUG)
log = logging.getLogger(__name__)

RUN_UID = os.getuid()
RUN_GID = os.getgid()


class BuildFailed(RuntimeError):
    pass


@contextmanager
def init_volumes(job_id: str, variables, pipeline: Pipeline):
    """Create a scratchdir and populate it with stuff to be volume mounted in.
    The scratchdir is a temporary folder on the host, volume mounted into the container, where inputs can be passed.
    This could be files with content from the HTTP request that fired up the job, but we can also copy in source code already existing on the host.
    As a result, you can either put the source code in the build container, or provide it afterwards - it doesn't really matter.
    """
    tempdir = Path(os.environ.get("SCRATCH_DIR"))
    scratchdir = tempdir / job_id
    log.info(f"Preparing scratchdir {scratchdir}")

    if scratchdir.exists():
        log.warning(
            "!! Scratchdir already exists, possibly retrying a failed job. Deleting"
        )
        shutil.rmtree(scratchdir)
    scratchdir.mkdir(parents=True)

    try:
        # Some directories we always make
        # inputs are used for variables
        input_dir = scratchdir / "inputs"
        # outputs is where we export from
        output_dir = scratchdir / "out"

        input_dir.mkdir()
        output_dir.mkdir()

        # Outputs go to a hardcoded place for now, inputs are a bit more tricky.
        volumes = ["{}:{}".format(output_dir.absolute(), "/output")]

        # Copy code files
        code_dir: Path | None = None
        if pipeline.build.build_material_source is not None:
            code_dir = scratchdir / "code"
            pipeline.build.get_code(code_dir)
            volumes.append(f"{code_dir.absolute()!s}:{pipeline.build.workdir}")

        # Ensure permissions
        # yolo
        """
        log.info(f"Chowning with user {RUN_UID}:{RUN_GID}")
        shutil.chown(code_dir, user=RUN_UID, group=RUN_GID)
        for root, dirs, files in os.walk(code_dir):
            for directory in dirs:
                shutil.chown(Path(root, directory), user=RUN_UID, group=RUN_GID)
            for file in files:
                shutil.chown(Path(root, file), user=RUN_UID, group=RUN_GID)

        """
        volumes.extend(pipeline.input.create_variable_files(input_dir, variables))
        volumes.extend(pipeline.build.shared_cache)

        log.info("Created files")

        yield volumes, output_dir
    finally:
        # Clean up even when the build fails or times out, so a retry starts fresh
        log.info(f"Cleaning up scratchdir {scratchdir}")
        try:
            shutil.rmtree(scratchdir)
        except OSError:
            log.exception("Could not clean up scratch directory %s", scratchdir)


def docker_exec_run(container, pwd: str, command: str, user: str, environment=None):
    log.debug(f"Docker exec run: user={user} command={command}")
    api = container.client.api
    exec_id = api.exec_create(
        container.id, command, workdir=pwd, user=user, environment=environment, tty=True
    )
    stream = api.exec_start(exec_id, stream=True)

    collected_lines = []
    line_builder = ""
    for line in stream:
        line_builder += line.decode()
        if "\n" in line_builder:
            contents = line_builder.split("\n")
            for content in contents:
                log.debug(f"docker STDOUT/ERR: {content}")
                collected_lines.append(content)
            line_builder = contents[-1]
    if line_builder:
        collected_lines.append(line_builder)

    exit_code = api.exec_inspect(exec_id)["ExitCode"]
    return "\n".join(collected_lines), exit_code


def get_job_environment(pipeline: Pipeline, variables, job_id: str):
    environment = pipeline.get_env_variables(variables)
    environment["JIHANKI_JOB_ID"] = job_id
    environment["JIHANKI_JOB_ID_SHORT"] = job_id[:8]
    return environment


def run_job(variables, pipeline):
    job = get_current_job()
    started_at = datetime.now(timezone.utc)
    log.info(f"Job is running, job id {job.id}")
    try:
        _run_job(job.id, variables, pipeline, started_at)
    except Exception as error:
        log.exception("Build job %s failed", job.id)
        # Docker and destination exceptions can contain sensitive configuration.
        if isinstance(error, JobTimeoutException):
            reason = "Build exceeded its configured timeout"
        elif isinstance(error, (BuildFailed, NoArtifactsError)):
            reason = str(error)
        else:
            reason = type(error).__name__
        pipeline.notify_failure(job.id, reason, started_at)
        raise


def _run_job(job_id, variables, pipeline, started_at):
    with init_volumes(job_id, variables, pipeline) as (volumes, output_dir):
        log.info("Launching with volumes:")
        for volume in volumes:
            log.info(f" -> {volume}")
        # Set up docker connection
        client = docker.from_env()
        if pipeline.build.regcred_directory != "":
            log.info(
                f"Logging in to registry defined at {pipeline.build.regcred_directory}"
            )
            client.login(
                username="foo", dockercfg_path=pipeline.build.regcred_directory
            )
            log.info("Login succeeded?")

        log.info(f"Container is {pipeline.build.container}, preparing to build...")

        should_pull = pipeline.build.force_pull
        if not should_pull:
            try:
                client.images.get(pipeline.build.container)
                log.info("Image already exists locally, not pulling")
            except docker.errors.ImageNotFound:
                log.info("Image doesn't exist locally, pulling")
                should_pull = True

        if should_pull:
            log.info("Pulling image")
            client.images.pull(pipeline.build.container)
            log.info("Image has been pulled")

        workdir = pipeline.build.workdir
        container_user = pipeline.build.user or f"{RUN_UID}:{RUN_GID}"

        log.debug("Creating supporting container")
        environment = get_job_environment(pipeline, variables, job_id)

        log.debug(
            f"Creating container with volumes {volumes}, environment {environment}, user {container_user}"
        )

        container = client.containers.create(
            pipeline.build.container,
            ["sleep", "1000000"],
            volumes=volumes,
            environment=environment,
            user=container_user,
            detach=True,
        )
        build_logs = []
        try:
            container.start()
            if pipeline.build.privileged_command:
                output, exit_code = docker_exec_run(
                    container,
                    workdir,
                    pipeline.build.privileged_command,
                    "root",
                    environment,
                )
                build_logs.append(output)
                if exit_code != 0:
                    raise BuildFailed(
                        f"Privileged command exited with code {exit_code}"
                    )

            output, exit_code = docker_exec_run(
                container, workdir, pipeline.build.command, container_user, environment
            )
            build_logs.append(output)
            if exit_code != 0:
                raise BuildFailed(f"Build command exited with code {exit_code}")
        finally:
            try:
                container.remove(force=True)
            except (docker.errors.DockerException, OSError):
                log.exception("Could not remove the build container for job %s", job_id)
            if build_logs:
                try:
                    pipeline.build.persist_build_logs(job_id, "\n".join(build_logs))
                except OSError:
                    log.exception("Could not save build logs for job %s", job_id)

        pipeline.deliver(job_id, True, output_dir, started_at)
