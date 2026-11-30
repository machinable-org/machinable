Requires the Slurm command-line tools (`sbatch`, `squeue`, `scancel`) on the host.

## Usage

```python
from machinable import get

with get("slurm", {"ranks": 8, "preamble": "mpirun"}):
    ...  # your component
```

Before submitting, the execution lists the jobs and asks `Proceed? [Y/n]`. Set `confirm` to `False` to submit without asking. Without a terminal to answer on (a server, an agent, a script whose standard input is not a terminal) it does not ask and submits.
