"""The most a batch script asks of Slurm: its time limit and its number of CPUs.

``read_request`` reads the ``#SBATCH`` lines the way sbatch does: only those that start with
``#SBATCH`` and stand before the first command, all their words taken together, the last value of
a repeated option winning. Of a range it takes the most.

sbatch takes options from other lines too, and a script with one of those is refused: ``#PBS`` and
``#BSUB`` lines, which it reads after the first command as well and which override ``#SBATCH``,
and ``#SLURM`` lines before the first command.

What the script alone does not bound is refused, never guessed: an option that hands the CPU
count to the cluster, one that runs the job more than once, any option this module does not know
(sbatch also takes abbreviated names, so an unknown name may stand for one that matters), and
any value of an option that affects the cost that is not in one of the few plain ``FORMS``.

Not covered, because only the cluster knows it: a partition that gives or bills whole nodes or
raises a job to its own least number of nodes, a memory request that is billed as CPUs or raises
their number, CPUs rounded up to whole cores, GPU billing, a rerun after a node failure or a
preemption, a cluster that lets jobs run past their time limit (``OverTimeLimit``), and jobs the
script itself submits.
"""

import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass

DIRECTIVE = "#SBATCH"
MISSPELT = "#SLURM"  # sbatch reads it as "#SBATCH", so only before the first command
FOREIGN_DIRECTIVES = ("#PBS", "#BSUB")  # sbatch looks for these after the first command too
WHITESPACE = " \t\r\v\f"

# The accepted forms of every option that affects the cost: a pattern, and its words for the
# author. sbatch reads more forms, some as more than they seem to say (--nodes=1-0 has no upper
# limit), so any other value is refused, never interpreted.
_N = "[1-9][0-9]{0,8}"
_GPUS = f"(?:[A-Za-z][A-Za-z0-9_]*:)?{_N}"
_COUNT_FORM = (_N, "a whole number above 0, such as 4")
_GPU_FORM = (_GPUS, "one number above 0, or one type and a number, such as 4 or a100:4")
_MEMORY_FORM = (f"{_N}[KMGTkmgt]?", "an amount above 0, such as 16G; 0 is all of a node's memory")
_TIME_FORM = (  # not all zeros, and too few digits to overflow Slurm's 32-bit seconds
    r"(?=.*[1-9])(?:[0-9]{1,4}-)?[0-9]{1,5}(?::[0-9]{1,5}){0,2}",
    "a time above 0 (0 is no limit) as minutes, minutes:seconds, hours:minutes:seconds, "
    "days-hours, days-hours:minutes or days-hours:minutes:seconds",
)
FORMS = {
    "nodes": (f"{_N}(?:-{_N})?", "a number above 0 or a range from low to high, such as 2 or 1-4"),
    "ntasks": _COUNT_FORM,
    "ntasks-per-node": _COUNT_FORM,
    "tasks-per-node": _COUNT_FORM,
    "cpus-per-task": _COUNT_FORM,
    "gpus": _GPU_FORM,
    "gpus-per-node": _GPU_FORM,
    "gpus-per-task": _GPU_FORM,
    "gres": (f"gpu:{_GPUS}|(?!.*(?i:gpu)).+", "GPUs alone, as gpu:4 or gpu:a100:4"),
    "mem": _MEMORY_FORM,
    "mem-per-cpu": _MEMORY_FORM,
    "mem-per-gpu": _MEMORY_FORM,
    "time": _TIME_FORM,
    "time-min": _TIME_FORM,
}

SHORT = {
    "A": "account", "a": "array", "b": "begin", "B": "extra-node-info", "c": "cpus-per-task",
    "C": "constraint", "d": "dependency", "D": "chdir", "e": "error", "F": "nodefile",
    "G": "gpus", "H": "hold", "i": "input", "J": "job-name", "k": "no-kill", "L": "licenses",
    "m": "distribution", "M": "clusters", "n": "ntasks", "N": "nodes", "o": "output",
    "O": "overcommit", "p": "partition", "q": "qos", "Q": "quiet", "s": "oversubscribe",
    "S": "core-spec", "t": "time", "v": "verbose", "w": "nodelist", "W": "wait", "x": "exclude",
}  # fmt: skip
# Options without a value, with a value only after "=", and with a value. None of them raises
# the number of CPUs or the run time, except the ones ``read_request`` looks at.
FLAGS = frozenset(
    "contiguous hold ignore-pbs no-requeue overcommit oversubscribe parsable quiet stepmgr "
    "use-min-nodes verbose wait".split()
)
OPTIONAL_VALUE = frozenset("get-user-env nice no-kill oom-kill-step propagate".split())
WITH_VALUE = frozenset(
    "account acctg-freq batch bb bbf begin chdir cluster-constraint clusters comment constraint "
    "container container-id cpu-freq cpus-per-task deadline delay-boot dependency distribution "
    "error exclude export export-file gpu-bind gpu-freq gpus gpus-per-node gpus-per-task "
    "gres gres-flags input job-name kill-on-invalid-dep licenses mail-type mail-user mcs-label "
    "mem mem-bind mem-per-cpu mem-per-gpu nodes ntasks ntasks-per-node open-mode output partition "
    "prefer priority profile qos reservation signal switches tasks-per-node time time-min tmp "
    "tres-bind wait-all-nodes wckey".split()
)
_WHOLE_NODES = "the job is then given every CPU of its nodes"
_SITE = "the number of CPUs then depends on the cluster's nodes"
UNBOUNDED = {
    "array": "a job array runs the script many times",
    "requeue": "a requeued job runs again from its start, with its full time limit",
    "exclusive": _WHOLE_NODES,
    "reboot": _WHOLE_NODES,
    "core-spec": _WHOLE_NODES,
    "thread-spec": _WHOLE_NODES,
    "nodelist": "the list can add nodes; use --nodes",
    "nodefile": "the list can add nodes; use --nodes",
    "spread-job": "the tasks are then spread over as many nodes as possible; use --nodes",
    "cpus-per-gpu": "use --cpus-per-task",
    "tres-per-task": "use --cpus-per-task and --gres",
    "gpus-per-socket": "use --gres or --gpus-per-node",
    "ntasks-per-gpu": "use --ntasks or --ntasks-per-node",
    "mincpus": "use --ntasks-per-node and --cpus-per-task",
    "ntasks-per-core": _SITE,
    "ntasks-per-socket": _SITE,
    "extra": "Slurm 22.05 and older read it as --extra-node-info, which can add tasks; remove it",
    "extra-node-info": _SITE,
    "sockets-per-node": _SITE,
    "cores-per-socket": _SITE,
    "threads-per-core": _SITE,
    "hint": _SITE,
}


class UnreadableRequest(ValueError):
    """The script's request cannot be read or bounded; the message is for its author."""


@dataclass(frozen=True)
class SlurmRequest:
    minutes: int
    cpus: int
    hint: str = ""  # how to ask for fewer CPUs when the count is high for want of an option
    names_job: bool = False  # the script sets its own job name

    @property
    def cpu_hours(self) -> float:
        return self.cpus * self.minutes / 60


def _words(line: str) -> list[str]:
    """The words of one directive line, without its trailing comment."""
    if "\\" in line:
        raise UnreadableRequest(f"a backslash in {line.strip()!r} cannot be checked; remove it")
    lexer = shlex.shlex(line[len(DIRECTIVE) :], posix=True)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = WHITESPACE, True, "#"
    try:
        words = list(lexer)
    except ValueError:
        raise UnreadableRequest(f"a quotation mark is not closed in {line.strip()!r}") from None
    if "" in words:
        raise UnreadableRequest(f"an empty value in {line.strip()!r} cannot be checked; remove it")
    for word in words:  # even as a value: sbatch then drops the rest of the line
        if word.lower() in ("hetjob", "packjob"):
            raise UnreadableRequest(f"#SBATCH {word} (a heterogeneous job) cannot be bounded")
    return words


def _header_words(script: str) -> list[str]:
    """Every word of the ``#SBATCH`` lines before the first command, where sbatch stops."""
    words: list[str] = []
    in_header = True
    for line in script.split("\n"):
        if line.startswith(FOREIGN_DIRECTIVES) or (in_header and line.startswith(MISSPELT)):
            raise UnreadableRequest(
                f"sbatch may read the line {line.strip()!r} as options; write options as "
                "#SBATCH and comments with a space after the #"
            )
        if in_header and line.startswith(DIRECTIVE):
            words += _words(line)
        elif line.strip(WHITESPACE) and not line.lstrip(WHITESPACE).startswith("#"):
            in_header = False
    return words


def _check_known(name: str, written: str) -> None:
    if name in UNBOUNDED:
        raise UnreadableRequest(
            f"#SBATCH --{name} cannot be checked against max_cpu_hours: {UNBOUNDED[name]}"
        )
    if name not in FLAGS | OPTIONAL_VALUE | WITH_VALUE:
        raise UnreadableRequest(
            f"#SBATCH {written} is not an option this check knows; write the full name of an "
            "option of sbatch, or remove it"
        )


def _plain(name: str, value: str) -> str:
    """``value``, if it has the accepted form of an option that affects the cost."""
    pattern, form = FORMS.get(name, (".*", ""))
    low, _, high = value.partition("-")
    if not re.fullmatch(pattern, value) or (name == "nodes" and high and int(low) > int(high)):
        raise UnreadableRequest(
            f"#SBATCH --{name} {value!r} cannot be checked against max_cpu_hours; write {form}"
        )
    return value


def _following(name: str, rest: Iterator[str]) -> str:
    value = next(rest, None)
    if value is None:
        raise UnreadableRequest(f"#SBATCH --{name} has no value")
    return value


def _options(words: list[str]) -> dict[str, str]:
    """Option name -> its last value ("" for one without), read as getopt_long does."""
    found: dict[str, str] = {}
    rest = iter(words)
    for word in rest:
        if word in ("-", "--") or not word.startswith("-"):
            raise UnreadableRequest(f"{word!r} on a #SBATCH line is not an option")
        if word.startswith("--"):
            name, equals, value = word[2:].partition("=")
            _check_known(name, f"--{name}")
            if equals and name in FLAGS:
                raise UnreadableRequest(f"#SBATCH --{name} takes no value")
            if not equals and name in WITH_VALUE:
                value = _following(name, rest)
            found[name] = _plain(name, value)
            continue
        letters = word[1:]
        while letters:  # short options may be written together, the last one with its value
            letter, letters = letters[0], letters[1:]
            name = SHORT.get(letter, "")
            _check_known(name, f"-{letter}")
            if name in FLAGS:
                found[name] = ""
                continue
            value = letters or (_following(name, rest) if name in WITH_VALUE else "")
            found[name] = _plain(name, value)
            break
    return found


def _minutes(value: str) -> int:
    days, dash, clock = value.rpartition("-")
    fields = [int(part) for part in clock.split(":")]
    if not dash and len(fields) < 3:
        fields = [0, *fields]  # without days, one or two fields start at the minutes
    hours, minutes, seconds = (*fields, 0, 0)[:3]
    seconds += ((int(days or 0) * 24 + hours) * 60 + minutes) * 60
    return -(-seconds // 60)  # Slurm counts whole minutes, rounded up


def _check_values(options: dict[str, str]) -> None:
    for name in ("constraint", "prefer"):
        if "*" in options.get(name, ""):
            raise UnreadableRequest(f"--{name} with node counts (*) cannot be bounded; use --nodes")
    if options.get("distribution", "").lower().startswith("a"):
        raise UnreadableRequest("--distribution=arbitrary takes its nodes from a list; use --nodes")
    if "expand" in options.get("dependency", "").lower():
        raise UnreadableRequest("--dependency=expand adds the nodes to another job; remove it")
    per_node = "gpus-per-node" in options or options.get("gres", "").startswith("gpu:")
    if per_node and "gpus-per-task" in options:
        raise UnreadableRequest(
            "--gpus-per-task next to GPUs per node makes Slurm set the number of tasks on a "
            "node itself; use --ntasks-per-node instead of --gpus-per-task"
        )
    on_gpus = per_node or "gpus" in options or "gpus-per-task" in options
    if on_gpus and "cpus-per-task" not in options:
        raise UnreadableRequest(
            "a job with GPUs must set --cpus-per-task: without it the cluster decides how many "
            "CPUs come with each GPU"
        )
    if "gpus-per-task" in options and "ntasks" not in options:
        raise UnreadableRequest("--gpus-per-task needs --ntasks to bound the number of tasks")


def _most_cpus(options: dict[str, str]) -> tuple[int, str]:
    """The most CPUs, and a hint when only the GPUs without --nodes make them that many."""
    _check_values(options)
    hint = ""
    tasks = int(options.get("ntasks", 1))
    per_node = int(options.get("ntasks-per-node", 1))
    gpus = int(options.get("gpus", "0").rpartition(":")[2])
    if "nodes" in options:
        nodes = int(options["nodes"].rpartition("-")[2])
    else:
        # Slurm takes the nodes the tasks need, and at most one for each GPU. With
        # --ntasks-per-node it uses no node that lacks the CPUs or GPUs for that many tasks.
        nodes = -(-tasks // per_node)
        if gpus > nodes:
            nodes = gpus
            hint = (
                f"without --nodes each of the {gpus} GPUs counts as a node of its own, so set "
                "--nodes=1 if one node has them all"
            )
    # Slurm reserves the CPUs of ``per_node`` tasks on every node, even when --ntasks is lower.
    return max(tasks, nodes * per_node) * int(options.get("cpus-per-task", 1)), hint


def read_request(script: str) -> SlurmRequest:
    """The time limit and the most CPUs of ``script``, or ``UnreadableRequest``."""
    options = _options(_header_words(script))
    if "tasks-per-node" in options:  # sbatch's other name for the same option
        if "ntasks-per-node" in options:
            raise UnreadableRequest("--tasks-per-node and --ntasks-per-node are the same option")
        options = {**options, "ntasks-per-node": options["tasks-per-node"]}
    if "time" not in options:
        raise UnreadableRequest(
            "the template script must set a time limit that sbatch reads: a line that starts "
            "with #SBATCH --time= and stands before the first command"
        )
    minutes = _minutes(options["time"])
    cpus, hint = _most_cpus(options)
    return SlurmRequest(minutes=minutes, cpus=cpus, hint=hint, names_job="job-name" in options)
