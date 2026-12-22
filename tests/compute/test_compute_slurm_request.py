"""What a template's ``#SBATCH`` lines ask for: the time limit and the most CPUs."""

import pytest

from growbridge.compute.slurm_request import UnreadableRequest, read_request


def script(*lines: str) -> str:
    """A batch script with these header lines, then one command."""
    return "\n".join(["#!/bin/bash", *lines, "python run.py", ""])


def directives(*options: str) -> str:
    return script("#SBATCH --time=60", *(f"#SBATCH {option}" for option in options))


# --- the time limit --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "minutes"),
    [
        ("90", 90),
        ("90:00", 90),
        ("1:01", 2),  # Slurm rounds seconds up to the next minute
        ("0:30", 1),
        ("01:30:00", 90),
        ("01:30:01", 91),
        ("2-0", 2880),
        ("1-12", 2160),
        ("1-12:30", 2190),
        ("1-12:30:30", 2191),
        ("0-0:10", 10),
    ],
)
@pytest.mark.parametrize("spelling", ["--time={}", "--time {}", "-t {}", "-t{}", '--time="{}"'])
def test_slurm_request_reads_every_documented_time_format(value, minutes, spelling):
    request = read_request(script(f"#SBATCH {spelling.format(value)}"))

    assert request.minutes == minutes


@pytest.mark.parametrize(
    "value",
    ["", "ten", "1h", "10m", "1:2:3:4", "1-2:3:4:5", "1-2-3", "1-", "-5", ":10", "10:", "1.5"]
    + ["$LIMIT", "<time>", "=10", "9" * 5000, "1-" + "0" * 5000],
)
def test_slurm_request_refuses_a_time_slurm_would_not_read(value):
    with pytest.raises(UnreadableRequest, match="--time"):
        read_request(script(f"#SBATCH --time={value}"))


@pytest.mark.parametrize("value", ["0", "00:00:00", "0-0", "-1", "infinite", "UNLIMITED"])
def test_slurm_request_refuses_a_time_that_means_no_limit(value):
    with pytest.raises(UnreadableRequest, match="no time limit"):
        read_request(script(f"#SBATCH --time={value}"))


def test_slurm_request_short_time_with_an_equals_sign_is_not_read_by_slurm():
    with pytest.raises(UnreadableRequest, match="'=10'"):
        read_request(script("#SBATCH -t=10"))


# --- which lines count -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "#!/bin/bash\nmodule load x\n#SBATCH --time=10\nrun\n",  # after the first command
        "#!/bin/bash\n #SBATCH --time=10\nrun\n",  # indented: a plain comment for sbatch
        "#!/bin/bash\n##SBATCH --time=10\nrun\n",
        "#!/bin/bash\n# SBATCH --time=10\nrun\n",
        "#!/bin/bash\n#sbatch --time=10\nrun\n",
        "#!/bin/bash\n#SBATCH -n 1 # --time=10\nrun\n",  # behind a comment sign
        "#!/bin/bash\n#SBATCH --comment=--time=10\nrun\n",
        "#!/bin/bash\n#SBATCH --time-min=10\nrun\n",
        "#!/bin/bash\nrun\n",
    ],
)
def test_slurm_request_a_time_limit_sbatch_does_not_read_is_no_time_limit(text):
    with pytest.raises(UnreadableRequest, match="must set a time limit"):
        read_request(text)


def test_slurm_request_comments_and_blank_lines_do_not_end_the_header():
    text = script("", "# settings", "   ", "  # more", "#SBATCH --time=10  # ten minutes")

    assert read_request(text).minutes == 10


def test_slurm_request_the_last_value_of_a_repeated_option_wins():
    text = script("#SBATCH -t 10 -c 2", "#SBATCH --time=20", "#SBATCH --cpus-per-task=8")

    assert (read_request(text).minutes, read_request(text).cpus) == (20, 8)


def test_slurm_request_options_after_the_first_command_are_not_counted():
    text = "#!/bin/bash\n#SBATCH --time=10\nrun\n#SBATCH --cpus-per-task=64\n"

    assert read_request(text).cpus == 1


def test_slurm_request_a_value_may_stand_on_the_next_directive_line():
    # sbatch joins the words of all its lines before it reads them
    assert read_request(script("#SBATCH --time", "#SBATCH 10")).minutes == 10
    with pytest.raises(UnreadableRequest, match="must set a time limit"):
        read_request(script("#SBATCH --comment", "#SBATCH --time=10"))


def test_slurm_request_reads_windows_line_ends():
    assert read_request("#!/bin/bash\r\n#SBATCH --time=10\r\nrun\r\n").minutes == 10


# --- the CPU count ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "cpus"),
    [
        ([], 1),
        (["--cpus-per-task=8"], 8),
        (["-c 8"], 8),
        (["-c8"], 8),
        (["--ntasks=4"], 4),
        (["-n4 -c2"], 8),
        (["--nodes=3"], 3),
        (["-N 1-4"], 4),  # the most of a range
        (["--nodes=1-15:4"], 15),
        (["--nodes=1,5,9"], 9),
        (["--nodes=1k"], 1024),
        (["--nodes=2", "--ntasks-per-node=96  --cpus-per-task=4  # full nodes"], 768),
        (["--nodes=2", "--tasks-per-node=4"], 8),
        (["--nodes=4", "--ntasks=2", "-c 8"], 32),  # a node gets at least one task's CPUs
        (["--nodes=2", "--ntasks=5", "--ntasks-per-node=4"], 8),
        (["--ntasks=10", "--ntasks-per-node=4"], 12),  # three nodes of four
        (["--ntasks-per-node=4"], 4),
        (["--gpus=4", "-c 16"], 64),  # up to one node per GPU
        (["--gpus=a100:2,v100:1", "-c 1"], 3),
        (["--gpus=4", "--nodes=1", "-c 16"], 16),
        (["--nodes=2", "--gres=gpu:a100:4", "--ntasks-per-node=4 --cpus-per-task=72"], 576),
        (["--ntasks=2", "--gpus-per-task=1", "-c 8"], 16),
        (["-Hn4"], 4),  # short options written together
        (["--gres=gres/gpu:a100:4", "-c 8"], 8),
        # a node without GPUs for all of its --ntasks-per-node tasks is not used: one node of four
        (["--gpus-per-task=2", "--ntasks=4", "--ntasks-per-node=4", "-c 8"], 32),
        (["--gpus-per-task=2", "--ntasks=4", "-c 8"], 32),
        (["--distribution=block:cyclic", "--ntasks=4"], 4),
        (["--use-min-nodes --contiguous --overcommit -s", "--ntasks=4"], 4),
    ],
)
def test_slurm_request_takes_the_most_cpus_the_options_can_use(options, cpus):
    assert read_request(directives(*options)).cpus == cpus


def test_slurm_request_ignores_options_that_do_not_change_the_cost():
    text = directives(
        "--account=project_1 -p small",
        "--mem=16G",
        "--mem-per-cpu=1000M",
        "-o slurm-%j.out -e 'my errors.txt'",
        '--bb="#BB_LUA SBF storagesize=10G path=/data"',
        "--gres=nvme:100",
        "--mail-type=END --no-requeue --nice --no-kill=off",
        "--get-user-env --get-user-env=10L",
        "--constraint=intel&fast",
        "--dependency=afterok:1",
    )

    assert read_request(text).cpus == 1


def test_slurm_request_cpu_hours_multiply_cpus_and_time():
    request = read_request(script("#SBATCH --time=01:30:00 --nodes=2 -c 4"))

    assert request.cpu_hours == 12.0


# --- what cannot be bounded ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("option", "named"),
    [
        ("--exclusive", "--exclusive"),
        ("--exclusive=user", "--exclusive"),
        ("--array=1-10", "--array"),
        ("-a 1-10", "--array"),
        ("--requeue", "--requeue"),
        ("--mem=0", "--mem"),
        ("--mem-per-cpu=0G", "--mem-per-cpu"),
        ("--cpus-per-gpu=8", "--cpus-per-gpu"),
        ("--core-spec=2", "--core-spec"),
        ("--thread-spec=2", "--thread-spec"),
        ("--mincpus=16", "--mincpus"),
        ("--hint=nomultithread", "--hint"),
        ("-B 2:4", "--extra-node-info"),
        ("--ntasks-per-core=1", "--ntasks-per-core"),
        ("--ntasks-per-gpu=2", "--ntasks-per-gpu"),
        ("--tres-per-task=cpu=4", "--tres-per-task"),
        ("-w node[1-5]", "--nodelist"),
        ('--constraint="[a*2&b*4]"', "--constraint"),
        ('--prefer="[a*2&b*4]"', "--prefer"),
        ("--spread-job --ntasks=4 --ntasks-per-node=4", "--nodes"),
        ("--distribution=arbitrary", "--distribution"),
        ("-m Arbitrary", "--distribution"),
        ("--dependency=expand:12", "--dependency"),
        ("--gres=gpu:4", "--cpus-per-task"),  # the site decides the CPUs of a GPU
        ("--gres=gres/gpu:4", "--cpus-per-task"),  # the same request, written in full
        ("--gres=nvme:10,gres/gpu:1", "--cpus-per-task"),
        ("--gres=gres/gres/gpu:1", "--cpus-per-task"),
        ("--gpus=gres/gpu:1", "--cpus-per-task"),
        ("--gpus-per-node=gres/gpu:1", "--cpus-per-task"),
        ("--tres-per-task=gres/gpu:1 -c 8", "--tres-per-task"),
        ("--gpus=1", "--cpus-per-task"),
        ("--gpus-per-node=2", "--cpus-per-task"),
        ("--gpus-per-task=1 -c 8", "--ntasks"),
        ("hetjob", "heterogeneous"),
        ("packjob", "heterogeneous"),
        (": --ntasks=4", "':'"),
        ("ntasks=4", "'ntasks=4'"),
        ("-- --ntasks=4", "'--'"),
        ("--ntask=4", "--ntask"),  # getopt takes abbreviations; this check does not guess them
        ("--timeless", "--timeless"),
        ("-Z", "-Z"),
        ("--hold=yes", "--hold"),
        ("--cpus-per-task", "--cpus-per-task"),
        ("--cpus-per-task=many", "--cpus-per-task"),
        ("--cpus-per-task=0", "--cpus-per-task"),
        ("--ntasks=$N", "--ntasks"),
        ("--ntasks-per-node=-1", "--ntasks-per-node"),
        ("--nodes=2-", "--nodes"),
        ("--nodes=<n>", "--nodes"),
        ("--gpus=many -c 1", "--gpus"),
        ('--comment="open', "quot"),
        ("--comment ''", "empty"),
        ("--ntasks=2 \\", "backslash"),
    ],
)
def test_slurm_request_refuses_what_it_cannot_bound_and_names_it(option, named):
    with pytest.raises(UnreadableRequest) as info:
        read_request(directives(option))

    assert named in str(info.value)


@pytest.mark.parametrize("line", ["#PBS -l nodes=2", "#BSUB -n 64", "#SLURM --ntasks=64"])
def test_slurm_request_refuses_directives_of_other_spellings_sbatch_may_read(line):
    with pytest.raises(UnreadableRequest, match=line.split()[0]):
        read_request(script("#SBATCH --time=10", line))


@pytest.mark.parametrize("line", ["#PBS -l walltime=99:00:00", "#BSUB -n 64", "#BSUB-n64"])
@pytest.mark.parametrize("before", ["run", "run \\", "cat <<'END'", "run\n" * 200])
def test_slurm_request_refuses_pbs_and_bsub_lines_after_a_command_too(line, before):
    # sbatch looks for these two beyond the first command, and they override #SBATCH lines
    with pytest.raises(UnreadableRequest, match=line[:4]):
        read_request(script("#SBATCH --time=10", before, line))


@pytest.mark.parametrize(
    "line",
    ["#SLURM --ntasks=64", " #PBS -l nodes=2", "\f#BSUB -n 64", "\r#PBS -J 1-9", "#pbs -J 1-9"]
    + ["##PBS -J 1-9", "# PBS -J 1-9", "echo '#PBS -J 1-9'"],
)
def test_slurm_request_accepts_lines_after_a_command_that_sbatch_does_not_read(line):
    assert read_request(script("#SBATCH --time=10", "run", line)).cpus == 1


@pytest.mark.parametrize("word", ["hetjob", "packjob", "HetJob"])
def test_slurm_request_refuses_a_hetjob_word_anywhere_on_a_line(word):
    # sbatch drops the word and the rest of its line, so it would not read --time=1 here
    with pytest.raises(UnreadableRequest, match="heterogeneous"):
        read_request(script(f"#SBATCH --time=1000 --account {word} --time=1", "#SBATCH --hold"))


@pytest.mark.parametrize(
    ("option", "named"),
    [("-J mine", True), ("-HJmine", True), ("--job-name=mine", True), ("-H -A J", False)],
)
def test_slurm_request_says_whether_the_script_names_its_job(option, named):
    assert read_request(directives(option)).names_job is named
