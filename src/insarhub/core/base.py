from abc import ABC, abstractmethod
from typing import List, Optional, Any, Type


def _compatible_processor(cp, pname: str) -> bool:
    """Whether an analyzer whose ``compatible_processor`` is ``cp`` can read the
    output of processor ``pname``.

    ``cp`` may be ``None`` / ``'all'`` (catch-all), a single processor name, or
    a tuple/list of names (an analyzer that serves several upstreams). The
    dolphin analyzers used to be the tuple case -- one class for both ISCE3
    upstreams -- until that silently gave NISAR stacks the S1 wavelength; they
    are now one class per upstream (ISCE3_Dolphin_S1_PL / ISCE3_Dolphin_NISAR_PL),
    each with a single name. The tuple form is still supported.
    """
    if cp in (None, 'all', pname):
        return True
    if isinstance(cp, (list, tuple, set)):
        return pname in cp or 'all' in cp
    return False


class BaseDownloader(ABC):
    """Abstract base class for all content downloaders.

    Subclasses must define a unique `name` class attribute. Upon subclass definition,
    the class is automatically registered in the global `Downloader` registry
    if `name` is set.

    Attributes:
        name (str): Unique identifier for this downloader. Used as the registry key.
        default_config (Optional[Type]): A config class instantiated with defaults
            when no config is provided to ``__init__``.

    Example:
        >>> class MyDownloader(BaseDownloader):
        ...     name = "my_downloader"
        ...     def search(self, query): ...
        ...     def download(self, item): ...
    """

    name: str
    default_config: Optional[Type] = None

    # Declarative schema for the "Search Filters" UI — each entry describes one
    # extra field beyond the universal AOI/date/maxResults/granule-name inputs
    # every downloader gets for free. Empty by default (no extra filters shown).
    # A subclass overrides this to expose whichever of its own config fields
    # make sense as a search filter; the frontend renders the form generically
    # from this list instead of hardcoding one downloader's fields.
    #
    # Entry shape: {
    #   "name":  str   — the actual config dataclass field name to set,
    #   "label": str   — UI label,
    #   "kind":  str   — "select" | "range" | "number" | "text",
    #   "group": str   — section heading to render under,
    #   "choices": list[str]  — required when kind == "select",
    # }
    search_filter_schema: List[dict] = []

    def __init__(self, config=None):
        """Initializes the downloader with an optional config.

        If no config is supplied and ``default_config`` is defined, an instance
        of ``default_config`` is created automatically.

        Args:
            config (Optional[Any]): A configuration object. If ``None`` and
                ``default_config`` is set, ``default_config()`` is used instead.
        """
        if config is None and self.default_config:
            self.config = self.default_config()
        else:
            self.config = config

    def __init_subclass__(cls, **kwargs):
        """Auto-registers named subclasses in the global Downloader registry.

        Args:
            **kwargs: Passed through to ``super().__init_subclass__``.
        """
        super().__init_subclass__(**kwargs)
        from .registry import Downloader
        if hasattr(cls, "name") and cls.name:
            Downloader.register(cls)
    
    # ------------------------------------------------------------------ #
    #  Abstract interface                                                #
    # ------------------------------------------------------------------ #

    @abstractmethod
    def search(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def download(self, *args, **kwargs) -> Any:
        pass
    
    @abstractmethod
    def filter(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def footprint(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def summary(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def reset(self, *args, **kwargs) -> Any:
        pass

    def pipeline(self) -> None:
        """Print the full compatible processor → analyzer tree for this downloader.

        Example::

            a = Downloader.create('S1_SLC')
            a.pipeline()
            # S1_SLC
            # └─ Hyp3_S1
            #    ├─ Hyp3_Mintpy_SBAS
            #    └─ Mintpy_SBAS_Base_Analyzer
        """
        from .registry import Processor, Analyzer

        dl_name = type(self).name
        procs = [
            (n, c) for n, c in Processor._registry.items()
            if getattr(c, 'compatible_downloader', None) in (None, 'all', dl_name)
        ]

        lines = [dl_name]
        for pi, (pname, _) in enumerate(procs):
            last_proc = pi == len(procs) - 1
            proc_prefix = '└─' if last_proc else '├─'
            proc_indent = '   ' if last_proc else '│  '
            lines.append(f"{proc_prefix} {pname}")

            anals = [
                n for n, c in Analyzer._registry.items()
                if _compatible_processor(getattr(c, 'compatible_processor', None), pname)
            ]
            for ai, aname in enumerate(anals):
                last_anal = ai == len(anals) - 1
                anal_prefix = '└─' if last_anal else '├─'
                lines.append(f"{proc_indent}{anal_prefix} {aname}")

        if len(lines) == 1:
            lines.append('└─ (no compatible processors registered)')

        print('\n'.join(lines))


class LocalProcessor(ABC):
    """Abstract base class for local (on-machine) processing backends.

    Mirrors the CloudProcessor interface so local processors feel identical
    from the user's perspective: submit jobs, refresh status, retry failures,
    watch until done, save/load job state, collect outputs.

    Subclasses that define a non-empty ``name`` attribute are automatically
    registered in the Processor registry.

    The lifecycle is a CONTRACT, not a suggestion: the CLI, the GUI and the
    Python API call every local processor the same way, with no per-processor
    branches, so every subclass must accept these exact calls
    (tier2_basic/test_processor_contract.py enforces it):

    ``submit(steps=None, force=False) -> dict``
        Start the work and return the job table. ``steps`` names steps/stages
        to (re)run -- only those listed in ``forceable_steps()``; ``force``
        re-runs work that already SUCCEEDED. A processor that cannot do either
        raises ValueError saying so, never TypeError.
    ``refresh(ls=None) -> dict``
        Re-read status from disk (and SLURM) and return the job table.
        ``ls`` optionally asks for per-command detail of one step.
    ``retry() -> dict``
        Resubmit what FAILED.
    ``watch(refresh_interval=...) -> dict``
        BLOCK until nothing is pending or running, then return the job table.
    ``cancel() -> None``
        Stop this workdir's work: SLURM managers first, then their children,
        then a local background executor.
    ``save() -> Path``
        Persist the job table; return where it went.

    Behaviour that used to be looked up by processor name is declared here
    instead -- see ``sbatch_template``, ``forceable_steps`` and
    ``prepare_pairs``.
    """

    name: str
    default_config: Optional[Type] = None

    # Saved-job-file convention, so generic CLI code (cli/main.py) can find
    # any local processor's job file without hardcoding one processor's
    # naming. JOBS_FILE: the filename saved by save() (e.g. "isce_jobs.json").
    # JOBS_SUBDIR: subdirectory under workdir the file lives in, or None if
    # it's written directly to workdir. Found via a real CLI gap: cli/main.py
    # used to hardcode "isce_jobs*.json" + an ISCE-specific subdirectory at
    # every refresh/retry/watch/cancel call site, which silently couldn't
    # find GMTSAR_S1's gmtsar_jobs.json at all.
    JOBS_FILE: Optional[str] = None
    JOBS_SUBDIR: Optional[str] = None

    # Content of a FRESH sbatch_options.json for this processor: its own
    # stage/step keys. Empty means the generic (ISCE2-numbered) template.
    SBATCH_DEFAULT_TEMPLATE: dict = {}

    def __init__(self, config=None):
        if config is None and self.default_config:
            self.config = self.default_config()
        else:
            self.config = config

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        from .registry import Processor
        if hasattr(cls, "name") and cls.name:
            Processor.register(cls)

    # ── declared behaviour (replaces name checks in the CLI and GUI) ────────

    @classmethod
    def sbatch_template(cls) -> dict:
        """The template a new sbatch_options.json gets for this processor."""
        if cls.SBATCH_DEFAULT_TEMPLATE:
            return cls.SBATCH_DEFAULT_TEMPLATE
        from insarhub.utils.hpc import _SBATCH_DEFAULT_TEMPLATE
        return _SBATCH_DEFAULT_TEMPLATE

    @classmethod
    def forceable_steps(cls) -> list[str]:
        """Names ``submit(steps=...)`` accepts. Empty: steps cannot be forced."""
        return []

    @classmethod
    def prepare_pairs(cls, pairs, *, slc_dir=None, orbit_dir=None) -> list[tuple]:
        """Turn downloader pair output (``stack_*.json``) into what ``__init__`` takes.

        The downloader writes bare ``(reference, secondary)`` scene names;
        most processors take exactly that.
        """
        return [tuple(str(x) for x in p) for p in pairs]

    # ── lifecycle ────────────────────────────────────────────────────────────

    @abstractmethod
    def submit(self, steps: Optional[List[str]] = None, force: bool = False) -> Any:
        pass

    @abstractmethod
    def refresh(self, ls: Any = None) -> Any:
        pass

    @abstractmethod
    def retry(self) -> Any:
        pass

    @abstractmethod
    def watch(self, refresh_interval: float = 60) -> Any:
        pass

    def cancel(self) -> None:
        """Stop this workdir's work. Every built-in local processor overrides
        this; it is not abstract so that a third-party subclass written before
        cancel() joined the contract still instantiates."""
        raise NotImplementedError(f"{type(self).__name__} does not support cancel()")

    @abstractmethod
    def save(self) -> Any:
        pass

class CloudProcessor(ABC):
    """Abstract base class for cloud-based processing backends.

    This class defines the required interface for implementing a HyP3
    processor. Subclasses must implement all abstract methods to support
    job submission, monitoring, downloading, retrying, and credit checks.

    Subclasses that define a non-empty `name` attribute will be
    automatically registered in the Processor registry.

    Attributes:
        name (str): Unique identifier for this downloader. Used as the registry key.
        default_config (Optional[Type]): A config class instantiated with defaults
            when no config is provided to ``__init__``.
    """
    name: str
    default_config: Optional[Type] = None

    def __init__(self, config=None):
        if config is None and self.default_config:
            self.config = self.default_config()
        else:
            self.config = config

    def __init_subclass__(cls, **kwargs):
        """Automatically register subclasses in the Processor registry.

        Any subclass that defines a non-empty `name` attribute will be
        registered upon class creation.
        """
        super().__init_subclass__(**kwargs)
        # 1. Handle Registration (The Recruiter)
        from .registry import Processor
        if hasattr(cls, "name") and cls.name:
            Processor.register(cls)

    @abstractmethod
    def submit(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def refresh(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def download(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def retry(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def watch(self, *args, **kwargs) -> Any:
        pass

    @abstractmethod
    def save(self, *args, **kwargs) -> Any:
        pass
    
    @abstractmethod
    def check_credits(self, *args, **kwargs) -> Any:
        pass

class BaseAnalyzer(ABC):
    name: str
    default_config: Optional[Type] = None

    def __init__(self, config=None):
        if config is None and self.default_config:
            self.config = self.default_config()
        else:
            self.config = config

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # 1. Handle Registration (The Recruiter)
        from .registry import Analyzer
        if hasattr(cls, "name") and cls.name:
            Analyzer.register(cls)

    @abstractmethod
    def run(self, steps: list[str] | None = None) -> Any:
        """Execute the analysis.

        ``steps`` carries named MintPy steps for the MintPy-family analyzers
        (``Mintpy_SBAS_Base_Analyzer`` subclasses). Self-contained analyzers
        (GMTSAR_SBAS, the dolphin PL analyzers) ignore it and run their whole pipeline
        in one call.
        """
        pass