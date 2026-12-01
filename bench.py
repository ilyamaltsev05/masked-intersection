import tomllib
import argparse
import subprocess
import csv


DEFAULT_GROUP = []
DEFAULT_WARMUPS = 3
DEFAULT_RUNS = 10


parser = argparse.ArgumentParser()
parser.add_argument("--warmup_runs", type=int, help="number of warmup runs")
parser.add_argument("--runs", type=int, help="number of runs of each experiment")
parser.add_argument("--group", nargs="*", help="experiments groups which should be run", dest="GROUP")


args = parser.parse_args()

if args.GROUP is not None:
    DEFAULT_GROUP = args.GROUP

if args.warmup_runs is not None:
    DEFAULT_WARMUPS = args.warmup_runs

if args.runs is not None:
    DEFAULT_RUNS = args.runs

with open("experiment.toml", "rb") as f:
    experiment = tomllib.load(f)

for group in experiment.keys():
    if not DEFAULT_GROUP or group in DEFAULT_GROUP:
        runs = experiment.get(group)
        if runs is not None:
            for run in runs:
                with open(run.get("time_output"), "w+") as csvtable:
                    writer = csv.writer(csvtable, delimiter=';')
                    writer.writerow(["Run", "Time", "Return code", "stderr"])

                    run_command_masked =  f'''./build/masked {run.get("alphabeth_size")} {run.get("graph_dir")}/{{1..{run.get("alphabeth_size")}}}.mtx {run.get("query_dir")}/{{1..{run.get("alphabeth_size")}}}.mtx {run.get("graph_dir")}/states.mtx {run.get("query_dir")}/states.mtx'''
                    # run_command_kronecker = f'''./build/straight {run.get("alphabeth_size")} {run.get("graph_dir")}/{{1..{run.get("alphabeth_size")}}}.mtx {run.get("query_dir")}/{{1..{run.get("alphabeth_size")}}}.mtx {run.get("graph_dir")}/states.mtx {run.get("query_dir")}/states.mtx'''

                    for _ in range(DEFAULT_WARMUPS):
                        subprocess.run(run_command_masked, shell=True, executable="/bin/bash", capture_output=True)
                    for run_number in range (DEFAULT_RUNS):
                        result = subprocess.run(run_command_masked, shell=True, executable="/bin/bash", capture_output=True)
                        writer.writerow([run_number + 1, result.stdout.decode(), result.returncode, result.stderr.decode()])
                    mem_command = f'heaptrack --record-only -o {run.get("memory_output")} {run_command_masked}'
                    print(mem_command)
                    subprocess.run(mem_command, executable="/bin/bash", shell=True, capture_output=True)
