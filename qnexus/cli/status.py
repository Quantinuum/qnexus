"""API status commands"""

import click
from halo import Halo

import qnexus as qnx
from qnexus.exceptions import AuthenticationError

from ..config import CONFIG


@click.command()
def status() -> None:
    """Get env status."""

    with Halo(spinner="dots"):
        current_user = None
        try:
            current_user = qnx.users.get_self()
        except AuthenticationError:
            current_user = None

    if current_user:
        click.echo(f"👤 Logged in as {current_user.display_name} / {CONFIG.url}")
    else:
        click.echo("Not signed in. Run qnx login to log in.")
