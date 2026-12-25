"""Shared entry for one connected campaign or skirmish. Keep the mode explicit."""

from ra2_campaign import main, options


def cli(argv=None):
    return main(options(argv, default_mode=None))


if __name__ == "__main__":
    cli()
