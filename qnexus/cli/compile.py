"""CLI for qnexus."""

from types import ModuleType

import click

from .utils import get_file_contents


@click.command()
@click.argument("guppy_filename")
@click.argument("hugr_filename")
@click.option("--watch", default=False)
def compile(guppy_filename: str, hugr_filename: str, watch: bool) -> None:
    """Compile a program to HUGR"""

    content_bytes = _compile(get_file_contents(guppy_filename))
    with open(hugr_filename or f"{guppy_filename}.hugr", "wb") as f:
        f.write(content_bytes)
    click.echo(f"HUGR bytes written to {hugr_filename}")


def _compile(contents: ModuleType) -> list[bytes]:
    """Compile a program to HUGR"""
    click.echo("Compiling program to .hugr...")
    if contents.main is None:
        raise Exception("No main function found.")
    program = contents.main
    return program.compile().to_bytes()
