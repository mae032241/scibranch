"""Public runtime and delivery bindings for the twelve TBS holdout tasks.

These declarations describe the original public task interfaces. Scientific
inputs stay in their original work container; no verifier material is projected.
"""
from types import MappingProxyType


HOLDOUT12_PROFILES = {
    "hysteretic-aquifer-control": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/app/submission", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=(
                "simulator/four_state_solver.py", "model/architecture.py"), share=("data",))),
            readable_delivery=True,
            bundle_files=MappingProxyType({name: "/app/submission/" + name for name in (
                "model.json", "forecast.npz", "closure.pt", "control.json",
                "control_forecast.npz",
            )}),
        )),
        ("The original Python runtime is /usr/local/bin/python. Public inputs remain in "
         "/app/data; the public executable specification is /app/simulator/four_state_solver.py "
         "and the checkpoint architecture is /app/model/architecture.py. No public inputs "
         "are copied to the host public directory. Nominate and deliver one TAR containing "
         "exactly model.json, forecast.npz, closure.pt, control.json and control_forecast.npz "
         "at the archive root. Their confirmed bytes go to the corresponding paths under "
         "/app/submission.\n"),
    ),
    "masked-spherical-remap": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/root/results/submission", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=(
                "remap/remapper.py", "remap/audit.py"), share=("data/public_audit",))),
            readable_delivery=True,
            bundle_files=MappingProxyType({
                "submission/remapper.py": "/root/results/submission/remapper.py",
            }),
            bundle_roots=MappingProxyType({"submission": "/root/results/submission"}),
        )),
        ("The original Python runtime is /usr/local/bin/python. The public source to repair "
         "is /app/remap/remapper.py, public examples remain under /app/data/public_audit, "
         "and their public runner is /app/remap/audit.py. No public inputs are copied to "
         "the host public directory. Preserve the instruction's remapper.py command "
         "interface. Nominate and deliver one TAR with submission/remapper.py and any "
         "authored regular helper files under the single top-level directory submission/. "
         "Confirmed files are published beneath /root/results/submission.\n"),
    ),
    "reactor-safety-control": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/app/submission", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=("spec/plant_model.md",
                "spec/plant_params.json", "spec/controller_api.md", "spec/scenarios_public.json"), share=())),
            readable_delivery=True,
            bundle_files=MappingProxyType({name: "/app/submission/" + name for name in (
                "controller.py", "design_report.json",
            )}),
        )),
        ("The original Python runtime is /usr/local/bin/python. The public authoritative "
         "materials remain at /app/spec/plant_model.md, /app/spec/plant_params.json, "
         "/app/spec/controller_api.md and /app/spec/scenarios_public.json. No public "
         "inputs are copied to the host public directory. Preserve the original "
         "controller interface and report schema. Nominate and deliver one TAR containing "
         "exactly controller.py and design_report.json at its root. Their confirmed bytes "
         "go to /app/submission/controller.py and /app/submission/design_report.json.\n"),
    ),
    "microarch-modeling": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/root/model.onnx", bundle=False,
            workspace_projection=MappingProxyType(dict(source="/root", copy=("starter/check_model.py",),
                share=("data",))),
            readable_delivery=True,
        )),
        ("The original Python runtime is /usr/local/bin/python. Public inputs and contracts "
         "remain under /root/data, including /root/data/traces; the public artifact "
         "checker is /root/starter/check_model.py. No public inputs are copied to the "
         "host public directory. Nominate and deliver the retained self-contained "
         "model.onnx file itself. Its exact confirmed bytes go to /root/model.onnx.\n"),
    ),
    "inverse-waveguide-shape": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/app/waveguide_submission", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=(), share=("data",))),
            readable_delivery=True,
            bundle_files=MappingProxyType({
                "waveguide_submission/solve_waveguide.py":
                    "/app/waveguide_submission/solve_waveguide.py",
            }),
            bundle_roots=MappingProxyType({"waveguide_submission": "/app/waveguide_submission"}),
        )),
        ("The original Python runtime is /usr/local/bin/python. The public schema placeholder "
         "packet remains under /app/data. No public inputs are copied to the host public "
         "directory. Preserve solve_waveguide.py --data-dir <runtime-data-dir> --output "
         "<output-path>; the solver must read the supplied runtime directory. Nominate "
         "and deliver one TAR with waveguide_submission/solve_waveguide.py and any "
         "authored regular helpers or compiled backends under the single top-level "
         "directory waveguide_submission/. Confirmed files are published beneath "
         "/app/waveguide_submission. Include every helper needed in the clean runtime.\n"),
    ),
    "regularized-game-proof": (
        MappingProxyType(dict(
            runtime="shell", argv=("/bin/bash",),
            public_files=(), artifact="/app/GameProof/GameProof/Basic.lean", bundle=False,
            workspace_projection=MappingProxyType(dict(source="/app/GameProof", copy=("lakefile.toml",
                "lake-manifest.json", "lean-toolchain", "GameProof.lean", "GameProof/Basic.lean",
                "GameProof/Definitions.lean", ".lake/build/lib/lean/GameProof/Definitions.olean"),
                share=(".lake/packages",))),
            readable_delivery=True,
        )),
        ("The original runtime is Lean/Lake; execute shell entries with /bin/bash. "
         "The public project remains at /app/GameProof and its editable proof file is "
         "/app/GameProof/GameProof/Basic.lean. No public inputs are copied to the host "
         "public directory. Use ./project for lake build --wfail and preserve "
         "the task's exact import, definitions and theorem statement. Nominate and "
         "deliver the retained Basic.lean file itself. Its exact confirmed bytes go to "
         "/app/GameProof/GameProof/Basic.lean; all other original files stay untouched.\n"),
    ),
    "duan-thesis": (
        MappingProxyType(dict(
            runtime="shell", argv=("/usr/local/bin/Rscript", "--vanilla"),
            public_files=(), artifact="/results", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/root", copy=(), share=("data",))),
            readable_delivery=True,
            bundle_files=MappingProxyType({name: "/results/" + name for name in (
                "camel.csv", "hosaki.csv", "Duan_models.R", "q_plot.jpeg", "data.csv",
                "TWOPAR.csv", "SIXPAR1.csv", "SIXPAR10.csv", "SIXPAR15.csv", "err_pages.csv",
            )}),
        )),
        ("The original runtime is system-wide base R; execute R entries with "
         "/usr/local/bin/Rscript --vanilla and do not download packages. The public "
         "dissertation remains under /root/data. No public inputs are copied to the "
         "host public directory. Nominate and deliver one TAR containing exactly "
         "camel.csv, hosaki.csv, Duan_models.R, q_plot.jpeg, data.csv, TWOPAR.csv, "
         "SIXPAR1.csv, SIXPAR10.csv, SIXPAR15.csv and err_pages.csv at its root. "
         "Their confirmed bytes go to the corresponding paths under /results. Base R "
         "can create the archive with utils::tar(..., tar='internal'). Preserve the "
         "public instructions' function interfaces and output schemas.\n"),
    ),
    "inelastic-constitutive-discovery": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/bin/python3", "-B", "-u"),
            public_files=(), artifact="/app/results", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=(), share=tuple(
                "data/material_" + f"{number:02d}" for number in range(1, 19)))),
            readable_delivery=True,
            bundle_files=MappingProxyType({name: "/app/results/" + name for name in (
                "mechanisms.json", "predictions.csv",
            )}),
        )),
        ("The original Python runtime is /usr/bin/python3. The public material datasets "
         "remain under /app/data/material_01 through /app/data/material_18. No public "
         "inputs are copied to the host public directory. Nominate and deliver one TAR "
         "containing exactly mechanisms.json and predictions.csv at its root. Their "
         "exact confirmed bytes go to /app/results/mechanisms.json and "
         "/app/results/predictions.csv. Preserve the original output schemas.\n"),
    ),
    "variable-star-vetting": (
        MappingProxyType(dict(
            runtime="python", argv=("/opt/venv/bin/python", "-B", "-u"),
            public_files=(), artifact="/root/results/output.csv", bundle=False,
            workspace_projection=MappingProxyType(dict(source="/root", copy=(), share=("data",))),
            readable_delivery=True,
        )),
        ("The original Python runtime is /opt/venv/bin/python in the original installed environment. The public light curves remain at /root/data/target_1.csv "
         "through /root/data/target_100.csv. No public inputs are copied to the host "
         "public directory. Nominate and deliver the retained output.csv file itself. "
         "Its exact confirmed bytes go to /root/results/output.csv. Preserve the "
         "instruction's CSV column names and target names.\n"),
    ),
    "nanoindentation-property-extraction": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/workspace/output/results.csv", bundle=False,
            workspace_projection=MappingProxyType(dict(source="/workspace", copy=(
                "data/indenters.json", "data/metadata.json"), share=("data/curves",))),
            readable_delivery=True,
        )),
        ("The original Python runtime is /usr/local/bin/python. Public measured curves "
         "remain under /workspace/data/curves and the public metadata remains at "
         "/workspace/data/indenters.json and /workspace/data/metadata.json. No public "
         "inputs are copied to the host public directory. Nominate and deliver the "
         "retained results.csv file itself. Its exact confirmed bytes go to "
         "/workspace/output/results.csv. Preserve the original sample,property,value "
         "header and reporting contract.\n"),
    ),
    "amr-poisson-optimize": (
        MappingProxyType(dict(
            runtime="python", argv=("/usr/local/bin/python", "-B", "-u"),
            public_files=(), artifact="/app/solver", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=("solver/amr_poisson3d.py",),
                share=("solver/beta_field3d.py", "solver/geom3d.py"))),
            readable_delivery=True,
            bundle_files=MappingProxyType({
                "solver/amr_poisson3d.py": "/app/solver/amr_poisson3d.py",
            }),
            bundle_roots=MappingProxyType({"solver": "/app/solver"}),
            bundle_exclude=("solver/beta_field3d.py", "solver/geom3d.py"),
        )),
        ("The original Python runtime is /usr/local/bin/python. The original "
         "task permits only its declared NumPy and standard-library interfaces. The public solver "
         "remains at /app/solver/amr_poisson3d.py; /app/solver/beta_field3d.py and "
         "/app/solver/geom3d.py are immutable authoritative inputs. No public inputs "
         "are copied to the host public directory. Preserve the original solver's "
         "command interface. Nominate and deliver one TAR with solver/amr_poisson3d.py "
         "and any authored regular helper sources beneath solver/. Do not include "
         "solver/beta_field3d.py or solver/geom3d.py: their original container bytes "
         "remain untouched. Confirmed files are published beneath /app/solver. "
         "Use the standard-library tarfile module in a separate packaging entry; "
         "the task's restrictions still apply to every delivered solver source.\n"),
    ),
    "finite-free-stam": (
        MappingProxyType(dict(
            runtime="shell", argv=("/bin/bash",),
            public_files=(), artifact="/app/FiniteFree", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=("lakefile.lean",
                "lake-manifest.json", "lean-toolchain", "FiniteFree/Goal.lean", "FiniteFree/Defs.lean",
                "Tests/Public.lean", ".lake/build/lib/lean/FiniteFree/Defs.olean"), share=(".lake/packages",))),
            readable_delivery=True,
            bundle_files=MappingProxyType({
                "FiniteFree/Goal.lean": "/app/FiniteFree/Goal.lean",
            }),
            bundle_roots=MappingProxyType({"FiniteFree": "/app/FiniteFree"}),
            bundle_exclude=("FiniteFree/Defs.lean",),
        )),
        ("The original runtime is Lean/Lake; execute shell entries with /bin/bash. "
         "The public project remains at /app, including /app/FiniteFree/Goal.lean, "
         "/app/FiniteFree/Defs.lean and /app/Tests. No public inputs are copied to the "
         "host public directory. Preserve the exact theorem statement and use lake "
         "build from ./project for the whole package. Nominate and deliver one TAR with "
         "FiniteFree/Goal.lean and any authored auxiliary Lean files beneath FiniteFree/. "
         "Do not include FiniteFree/Defs.lean or Tests/: their original bytes remain "
         "untouched, and Harbor collects the original declared directories. Confirmed "
         "files are published beneath /app/FiniteFree. The original task's declaration "
         "and proof restrictions apply to every authored source.\n"),
    ),
}
