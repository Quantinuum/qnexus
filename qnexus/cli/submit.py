"""CLI for qnexus."""

from typing import Literal
from uuid import UUID

import click
from colorama import Style
from guppylang.defs import GuppyFunctionDefinition
from halo import Halo
from tabulate import tabulate

import qnexus as qnx
from qnexus.cli.utils import get_file_contents
from qnexus.models.builder import Job, JobItem, Program
from qnexus.models.references import HUGRRef

from ..config import CONFIG
from .devices import backendConfigMap

active_project = qnx.projects.get_active_project()


def submitJob(job: Job):

    with Halo(text="Uploading program(s)...", spinner="dots"):
        uploaded_programs: dict[UUID, HUGRRef] = {}
        for item in job.items:
            if item.program.builder_id in list(uploaded_programs.keys()):
                pass
            else:
                ref = qnx.hugr.upload(
                    hugr_package=item.program.guppy.compile(),
                    name=item.program.name,
                )
                uploaded_programs[item.program.builder_id] = ref
                item.program.ref = ref

    with Halo(text="Submitting job...", spinner="dots"):
        n_shots = [i.n_shots for i in job.items]
        n_qubits = [i.n_qubits for i in job.items]

        return qnx.start_execute_job(
            name=job.name,
            programs=[item.program.ref for item in job.items],
            n_shots=n_shots,
            n_qubits=n_qubits,
            max_cost=job.max_cost,
            backend_config=job.backend_config,
        )


@click.command()
@click.argument("input")
@click.option("--name", "--n", default=None, show_default=True, help="Name of the job")
@click.option(
    "--maxcost", "--c", default=10, show_default=True, help="Max cost of the job."
)
@click.option(
    "--shots",
    "--s",
    default=1,
    show_default=True,
    help="Number of times to execute the program.",
)
@click.option(
    "--qubits", "--q", default=8, show_default=True, help="Expected qubit allocation."
)
@click.option("--backend", "--b", default="Selene")
@click.option("--project", "--p", default=active_project.id if active_project else None)
@click.option("--noverify", "--nv", flag_value=True, default=False)
def submit(
    input: str,
    name: str,
    maxcost: int,
    shots: int,
    qubits: int,
    project: UUID,
    backend: Literal[
        "Helios-1", "Helios-1SC", "Helios-1E", "Helios-1E-lite", "SelenePlus", "Selene"
    ],
    noverify: bool,
) -> None:
    """Run a program"""

    contents = get_file_contents(input)

    if contents.main is None:
        raise Exception("No main function found.")

    name = name or input

    config = backendConfigMap[backend]["getConfig"]()

    mode = "simple" if isinstance(contents.main, GuppyFunctionDefinition) else "builder"

    if mode == "simple":
        builder_def: Job = Job(
            name=name,
            project=project,
            backend_config=config,
            max_cost=maxcost,
            items=[
                JobItem(
                    program=Program(guppy=contents.main, name=input),
                    n_shots=shots,
                    n_qubits=qubits,
                ),
            ],
        )
    else:
        builder_def: Job = contents.main()

    if backend:
        builder_def.backend_config = config

    if maxcost:
        builder_def.max_cost = maxcost

    if name:
        builder_def.name = name

    job = builder_def

    if project:
        qnx.context.set_active_project(qnx.projects.get(id=project))

    if qnx.context.get_active_project() is None:
        raise Exception("No project set")

    if not noverify:
        click.echo("\n")
        click.echo(f"With file {input}: submit the following job to Nexus:")
        click.echo(
            tabulate(
                [
                    c
                    for c in [
                        [
                            Style.DIM + "Project",
                            Style.NORMAL
                            + qnx.context.get_active_project().annotations.name,
                        ],
                        [Style.DIM + "Job Name", Style.NORMAL + job.name],
                        [
                            Style.DIM + "Number of Items",
                            Style.NORMAL + str(len(job.items)),
                        ],
                        [
                            Style.DIM + "Qubits",
                            Style.NORMAL + str(job.items[0].n_qubits),
                        ]
                        if mode == "simple"
                        else None,
                        [Style.DIM + "Shots", Style.NORMAL + str(job.items[0].n_shots)]
                        if mode == "simple"
                        else None,
                        [
                            Style.DIM + "Device",
                            Style.NORMAL + f"{job.backend_config.type}",
                        ],
                        [
                            Style.DIM + "Max Cost",
                            Style.NORMAL + f"{job.max_cost} HQC(s)",
                        ],
                    ]
                    if c is not None
                ]
            )
        )
        click.confirm("Accept?", abort=True)

        job_ref = submitJob(job)

        click.echo("✅ Job successfully submitted.")
        click.echo(f"🔗 {CONFIG.url}/jobs/{job_ref.id}")
