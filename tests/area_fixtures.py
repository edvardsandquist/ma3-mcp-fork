"""What the simulated console and the general tests need to know about the patch: adding and deleting fixtures."""

# Tools with arguments that they need, for test_transport.py: {"ma3_x": [1, "y"]}
ARGUMENTS: dict = {}
# For test_faults.py, see EDITS and TOOLS there: {"name": (what happened before, the tool)}
FAULTS: dict = {}
# Options of commands that _options() in fake_ma3.py does not know yet, in small letters
OPTIONS: set = set()


def install(console):
    """Adds to a new console what this area needs. The Lua functions are in console.lua.globals()."""


def command(console, user, word, rest, options, text):
    """Runs a command. NotImplemented when it is none of this area. word is in small letters."""
    return NotImplemented


def find(console, address):
    """The object at an address that _find() in fake_ma3.py does not know."""
    return None


def look(console):
    """Everything that the tools of this area can change, to compare before and after."""
    return None
