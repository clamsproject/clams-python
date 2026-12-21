import inspect
import json
import logging
import os
import pathlib
import sys
import threading
import warnings
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from datetime import datetime
from urllib import parse as urlparser

__all__ = ['ClamsApp', 'ClamsPromptableApp', 'ClamsHFPromptableApp',
           'ClamsGGUFPromptableApp', 'PromptTask', 'ImagesPerPromptMode']

from typing import Union, Any, Optional, Dict, List, Mapping, Tuple, cast

from mmif import (
    Mmif, Document, DocumentTypes, View, AnnotationTypes, EmptyOutputWarning,
)
from mmif.utils.video_document_helper import (
    SamplingMode, SAMPLING_MODE_DESCRIPTIONS, SAMPLING_MODE_DEFAULT,
    _sampling_mode,
)
from mmif.utils.workflow_helper import generate_param_hash
from clams.appmetadata import AppMetadata, real_valued_primitives, python_type, map_param_kv_delimiter
from clams.envelop import unwrap_if_envelope

logging.basicConfig(
    level=getattr(logging, os.environ.get('CLAMS_LOGLEVEL', 'WARNING').upper(), logging.WARNING),
    format="%(asctime)s %(name)s %(levelname)-8s %(thread)d %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S")


_sampling_mode_choices = [m.value for m in SamplingMode]
_sampling_mode_description = (
    'Sampling mode for TimeFrame annotations. '
    'Has no effect when the app does not process TimeFrames. '
    + ' '.join(
        f'"{m.value}" {SAMPLING_MODE_DESCRIPTIONS[m]}'
        for m in SamplingMode
    )
)

falsy_values = [
    'False', 
    'false', 
    'F',
    'f',
    '0',
    0, 
    False
]


class ImagesPerPromptMode(Enum):
    """
    How :py:meth:`ClamsPromptableApp.chunk_tasks` sizes the chunks of a
    task that has more images than the cap. Both modes produce the same
    number of chunks; they differ in how images are spread over them.
    """
    #: Fill each chunk to the cap; the last chunk holds the remainder.
    MAX = 'max'
    #: Spread images evenly, so chunk sizes differ by at most one.
    BALANCED = 'balanced'


@dataclass(frozen=True)
class PromptTask:
    """
    One unit of promptable work: the images bundled into a single prompt,
    the annotations they were drawn from, and the annotation the response
    is anchored to.

    ``images`` and ``origins`` are parallel: ``origins[i]`` is the ``id``
    of the annotation (typically a ``TimePoint``) that ``images[i]`` was
    extracted from. ``source`` is the ``id`` of the coarse anchor
    (typically the parent ``TimeFrame``). The fields map directly onto
    :py:meth:`ClamsPromptableApp.response_to_grounded_textdocument`.
    ``source`` also serves as the join key for app-side data about the
    anchor, such as the TimeFrame label.

    :raises ValueError: if ``images`` and ``origins`` differ in length.
    """
    images: List[Any]
    origins: List[str]
    source: str

    def __post_init__(self):
        if len(self.images) != len(self.origins):
            raise ValueError(
                f"PromptTask images and origins must be parallel; got "
                f"{len(self.images)} images and {len(self.origins)} "
                f"origins for source {self.source!r}.")


class ClamsApp(ABC):
    """
    An abstract class to define API's for ClamsApps. A CLAMS app should inherit
    this class and then can be used with classes in :mod:`.restify` to work as
    web applications.

    Optional class attributes read by
    :meth:`clams.restify.Restifier.serve_production` (see :mod:`clams.restify`
    for their precedence):

    * ``RESTIFIER_PRODUCTION_WORKERS``: number of gunicorn workers.
    * ``RESTIFIER_PRODUCTION_MAX_REQUESTS``: requests a worker serves before
      it is replaced; ``0`` keeps workers.

    Declare them when the app holds something that must not be forked or
    restarted with the worker, e.g. a model loaded in a child process in 
    GGUF subclass of :class:`~clams.app.ClamsHFPromptableApp`. Also note that
    gunicorn configuration can be overridden with environment variables. 
    """
    # A set of "universal runtime parameters that can be used for both GET and POST anytime".
    # The behavioral changes based on these parameters must be implemented on the SDK level. 
    # This needs to stay as a list of dicts for compatibility with the metadata.py file (templated).
    universal_parameters: List[Dict[str, Any]] = [
        {
            'name': 'pretty', 'type': 'boolean', 'choices': None, 'default': False, 'multivalued': False,
            'description': 'The JSON body of the HTTP response will be re-formatted with 2-space indentation',
        },
        {
            'name': 'runningTime', 'type': 'boolean', 'choices': None, 'default': True, 'multivalued': False,
            'description': 'The running time of the app will be recorded in the view metadata',
        },
        {
            'name': 'hwFetch', 'type': 'boolean', 'choices': None, 'default': False, 'multivalued': False,
            'description': 'The hardware information (architecture, GPU and vRAM) will be recorded in the view metadata',
        },
        # tfSamplingMode is universal (not per-app) because it controls
        # how vdh.extract_frames_by_mode() selects frames from TimeFrames.
        # The value is intercepted in annotate() and pushed into a
        # contextvars.ContextVar so that any vdh call inside _annotate()
        # picks it up automatically; app developers never need to handle
        # this parameter themselves.
        {
            'name': 'tfSamplingMode', 'type': 'string',
            'choices': _sampling_mode_choices,
            'default': SAMPLING_MODE_DEFAULT.value,
            'multivalued': False,
            'description': _sampling_mode_description,
        },
    ]
    
    # this key is used to store users' raw input params in the parameter dict 
    # even after "refinement" (i.e., casting to proper data types)
    _RAW_PARAMS_KEY = "#RAW#"

    def __init__(self):
        self.metadata: AppMetadata = self._load_appmetadata()
        self._check_env_requirements()
        super().__init__()
        
        # data type spec to be used in type caster
        self.metadata_param_spec = {}
        self.annotate_param_spec = {}
        for param in ClamsApp.universal_parameters:
            # in addition to building the param spec, add them as regular params, so they are serialized in metadata
            self.metadata.add_parameter(**param)  
            self.metadata_param_spec[param['name']] = (param['type'], param.get('multivalued', False))
        for param_spec in self.metadata.parameters:
            self.annotate_param_spec[param_spec.name] = (param_spec.type, param_spec.multivalued)

        self.metadata_param_caster = ParameterCaster(self.metadata_param_spec)
        self.annotate_param_caster = ParameterCaster(self.annotate_param_spec)
        self.logger = logging.getLogger(str(self.metadata.identifier))
        
    def appmetadata(self, **kwargs: List[str]) -> str:
        """
        A public method to get metadata for this app as a string.

        :return: Serialized JSON string of the metadata
        """
        # cast only, no refinement
        casted = self.metadata_param_caster.cast(kwargs)
        pretty = casted.get('pretty', False)
        return self.metadata.jsonify(pretty)
    
    def _load_appmetadata(self) -> AppMetadata:
        """
        A private method to load the app metadata. This is called in __init__, 
        (only once) and it uses three sources to load the metadata (in the order 
        of priority):
        
        #. using a ``metadata.py`` file (recommended)
        #. using self._appmetadata() method (legacy, no longer recommended)
        
        In any case, :class:`~clams.appmetadata.AppMetadata` class must be useful.
        
        For metadata specification, 
        see `https://clams.ai/clams-python/appmetadata.jsonschema <../appmetadata.jsonschema>`_. 
        """
        cwd = pathlib.Path(inspect.getfile(type(self))).parent
        
        if (cwd / 'metadata.py').exists():
            import metadata as metadatapy
            metadata = metadatapy.appmetadata()
        else:
            metadata = self._appmetadata()
        return metadata

    def _check_env_requirements(self) -> None:
        """
        A private method to stop the app at startup when an environment
        variable declared in ``env_requirements`` of the app metadata is unset
        or empty. Only presence is checked, and the error message names the
        missing variables. Values are never stored, logged, or included in the
        message.

        :raises RuntimeError: if any required environment variable is unset
            or empty
        """
        # `os.environ.get` is used only for its truthiness, so no value is
        # kept in a local variable (some traceback tools print locals)
        missing = [env for env in self.metadata.env_requirements
                   if not os.environ.get(env.name)]
        if missing:
            listing = '\n'.join(f'  {env.name}: {env.description}'
                                 for env in missing)
            raise RuntimeError(
                f'{self.metadata.name} cannot start because these required '
                f'environment variables are unset or empty:\n{listing}\n'
                'See https://clams.ai/clams-python/clamsapp.html'
                '#clamsapp-envvars for how to pass them.')

    @abstractmethod
    def _appmetadata(self) -> AppMetadata:
        """
        An abstract method to generate the app metadata. 

        :return: A Python object of the metadata, must be JSON-serializable
        """
        raise NotImplementedError()

    @staticmethod
    def _check_mmif_compatibility(target_specver, input_specver):
        return target_specver.split('.')[:2] == input_specver.split('.')[:2]

    def annotate(self, mmif: Union[str, dict, Mmif], **runtime_params: List[str]) -> str:
        """
        A public method to invoke the primary app function. It's essentially a
        wrapper around :meth:`~clams.app.ClamsApp._annotate` method where some common operations
        (that are invoked by keyword arguments) are implemented.

        The input may be a raw MMIF (str, dict, or :class:`~mmif.serialize.mmif.Mmif`)
        or a JSON envelope wrapping both ``"parameters"`` and ``"mmif"``.
        Envelope detection and unwrapping happen here so every execution
        path (HTTP, CLI, direct Python API) is envelope-aware. When an
        envelope is given, its parameters are merged under ``runtime_params``
        (explicitly-passed parameters take priority on key collision).

        :param mmif: An input MMIF object, or a JSON envelope, to annotate
        :param runtime_params: An arbitrary set of k-v pairs to configure the app at runtime
        :return: Serialized JSON string of the output of the app
        """
        if not isinstance(mmif, Mmif):
            mmif, runtime_params = unwrap_if_envelope(mmif, runtime_params)
            mmif = Mmif(mmif)
        issued_warnings: List[Union[Warning, warnings.WarningMessage]] = []
        for key in runtime_params:
            if key not in self.annotate_param_spec:
                issued_warnings.append(UserWarning(f'An undefined parameter "{key}" (value: "{runtime_params[key]}") is passed'))
        # this will do casting + refinement altogether
        self.logger.debug(f"User parameters: {runtime_params}")
        refined = self._refine_params(**runtime_params)
        self.logger.debug(f"Refined parameters: {refined}")
        pretty = refined.get('pretty', False)
        sampling_mode_str = refined.get('tfSamplingMode', None)
        if sampling_mode_str is not None:
            _sampling_mode.set(SamplingMode(sampling_mode_str))
        t = datetime.now()
        signature = View()
        self.sign_view(signature, refined)
        with mmif.set_producer(signature) as producer:
            with warnings.catch_warnings(record=True) as ws:
                annotated, cuda_profiler = self._profile_cuda_memory(self._annotate)(mmif, **refined)
            producer.add_warnings(*issued_warnings, *ws)
            td = datetime.now() - t
            runningTime = refined.get('runningTime', False)
            hwFetch = refined.get('hwFetch', False)
            runtime_recs: Dict[str, Any] = {}
            if hwFetch:
                import multiprocessing
                import platform, shutil, subprocess
                runtime_recs['cpu'] = f"{platform.machine()}, {multiprocessing.cpu_count()} cores"
                runtime_recs['cuda'] = []
                # Use cuda_profiler data if available, otherwise fallback to nvidia-smi
                if cuda_profiler:
                    for gpu_name, mem_info in cuda_profiler.items():
                        total_str = self._cuda_memory_to_str(mem_info['total'])
                        available_str = self._cuda_memory_to_str(mem_info['available_before'])
                        peak_str = self._cuda_memory_to_str(mem_info['peak'])
                        runtime_recs['cuda'].append(
                            f"{gpu_name}, {total_str} total, {available_str} available, {peak_str} peak used"
                        )
                elif shutil.which('nvidia-smi'):
                    for gpu in subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader'], 
                                              stdout=subprocess.PIPE).stdout.decode('utf-8').strip().split('\n'):
                        name, mem = gpu.split(', ')
                        runtime_recs['cuda'].append(self._cuda_device_name_concat(name, mem))
            profiling_data: Dict[str, Any] = {}
            if runningTime:
                profiling_data['runningTime'] = str(td)
            if len(runtime_recs) > 0:
                profiling_data['hardware'] = runtime_recs
            if profiling_data:
                producer.set_view_metadata('appProfiling', profiling_data)
            return annotated.serialize(pretty=pretty, sanitize=True)

    @abstractmethod
    def _annotate(self, mmif: Mmif, _raw_parameters=None, **refined_parameters) -> Mmif:
        """
        An abstract method to generate (or load if stored elsewhere) the app 
        metadata at runtime. All CLAMS app must implement this.
        
        This is where the bulk of your logic will go.
        A typical implementation of this method would be 
        
        #. Create a new view (or views) by calling :meth:`~mmif.serialize.mmif.Mmif.new_view` on the input mmif object.
        #. Call :meth:`~clams.app.ClamsApp.sign_view` with the input runtime parameters for the record.
        #. Call :meth:`~mmif.serialize.view.View.new_contain` on the new view object with any annotation properties specified by the configuration.
        #. Process the data and create :class:`~mmif.serialize.annotation.Annotation` objects and add them to the new view. 
        #. While doing so, get help from :class:`~mmif.vocabulary.document_types.DocumentTypes`, :class:`~mmif.vocabulary.annotation_types.AnnotationTypes` classes to generate ``@type`` strings.
        #. Return the mmif object

        :param mmif: An input MMIF object to annotate
        :param runtime_params: An arbitrary set of k-v pairs to configure the app at runtime
        :return: A :class:`~mmif.serialize.mmif.Mmif` object of the annotated output, ready for serialization
        """
        raise NotImplementedError()
    
    def _refine_params(self, **runtime_params: List[str]):
        """
        Method to "fill" the parameter dictionary with default values, when a key-value is not specified in the input.
        The input map is not really "filled" as a copy of it is returned with addition of default values. 
        :param runtime_params: key-value pairs of runtime parameters
        :return: a copy of parameter map, with default values added
        :raises ValueError: when a value for a required parameter is not found in the input
        """
        if self._RAW_PARAMS_KEY in runtime_params:
            # meaning the dict is already refined, just return it 
            return runtime_params
        refined: Dict[str, Any] = {}
        
        casted = self.annotate_param_caster.cast(runtime_params)
        for parameter in self.metadata.parameters:
            if parameter.name in casted:
                if parameter.choices and casted[parameter.name] not in parameter.choices:
                    raise ValueError(f"Value for parameter \"{parameter.name}\" must be one of {parameter.choices}.")
                refined[parameter.name] = casted[parameter.name]
            elif parameter.default is not None:
                # have to cast the default values as well, since 
                # 1. `map` type default values are not actually expected as a map (dict)
                # 2. developers can use data type not matching the spec
                if isinstance(parameter.default, list):
                    casted_default = self.annotate_param_caster.cast({parameter.name: list(map(str, parameter.default))})
                else:
                    casted_default = self.annotate_param_caster.cast({parameter.name: [str(parameter.default)]})
                refined.update(casted_default)
            else:
                raise ValueError(f"Cannot find configuration for a required parameter \"{parameter.name}\".")
        # raw input params are hidden under a special key
        refined[self._RAW_PARAMS_KEY] = runtime_params
        return refined
    
    def get_configuration(self, **runtime_params):
        warnings.warn("ClamsApp.get_configuration() is deprecated. "
                      "If you are using this method in `_annotate()` method,"
                      "it is no longer needed since `clams-python>1.0.9`.", 
                      DeprecationWarning, stacklevel=2)
        return self._refine_params(**runtime_params)

    def sign_view(self, view: View, runtime_conf: dict) -> None:
        """
        A method to "sign" a new view that this app creates at the beginning of annotation.
        Signing will populate the view metadata with information and configuration of this app.

        The ``runtime_conf`` argument can be either "refined" or "raw" parameters,
        and what ends up recorded in the view metadata differs accordingly:

        * "refined" params: the output of :meth:`~clams.app.ClamsApp._refine_params`,
          identifiable by the presence of the internal ``_RAW_PARAMS_KEY`` marker.
          These carry both the user's raw input and the fully resolved configuration
          (declared parameters with their defaults filled in). Signing then populates
          **two** metadata fields: ``parameters`` with the raw user input (before
          defaults), and ``appConfiguration`` with the resolved configuration,
          including the universal parameters (e.g. ``pretty``, ``runningTime``,
          ``hwFetch``, ``tfSamplingMode``).
        * "raw" params: an unrefined ``Dict[str, List[str]]``. Only the
          ``parameters`` field is populated; there is no resolved configuration
          to record. See :meth:`~clams.app.ClamsApp.add_parameters_to_metadata`
          for the input channels these values come from and how each is recorded.

        These two cases exist because of two distinct execution paths. On the normal
        annotation path, :meth:`~clams.app.ClamsApp.annotate` refines the parameters
        before invoking :meth:`~clams.app.ClamsApp._annotate`, so a well-behaved app
        forwards those already-refined params here and gets the full two-field record.
        On the error path (:meth:`~clams.app.ClamsApp.set_error_view`), refinement may
        be exactly what failed (:meth:`~clams.app.ClamsApp._refine_params` raises on a
        missing required parameter or an invalid choice) so the error view is signed
        with the raw params to guarantee the error is still recorded.

        :param view: a view to sign
        :param runtime_conf: runtime configuration of the app, either refined
            (output of :meth:`~clams.app.ClamsApp._refine_params`) or raw k-v pairs
        """
        view.metadata.app = str(self.metadata.identifier)
        if self.metadata.app_tags:
            # item assignment stores the tags in the declared `appTags` field
            # when mmif-python has one, and as an additional property otherwise
            view.metadata['appTags'] = list(self.metadata.app_tags)
        if self._RAW_PARAMS_KEY in runtime_conf:
            for k, v in runtime_conf.items():
                if k == self._RAW_PARAMS_KEY:
                    self.add_parameters_to_metadata(view, v)
                else:
                    view.metadata.add_app_configuration(k, v)
        else:
            # unrefined params passed directly (no _RAW_PARAMS_KEY marker), e.g.
            # the error path; values are lists
            self.add_parameters_to_metadata(view, runtime_conf)

    def add_parameters_to_metadata(self, view: View, parameters: dict):
        """
        Record raw runtime parameters into the view's ``parameters`` metadata.

        The ``parameters`` argument reaches an app through one of three channels:

        #. a query string, when the app runs as an HTTP server (``app.py``, via
           :class:`~clams.restify.Restifier`);
        #. shell arguments, when the app runs as a CLI program (``cli.py``);
        #. a JSON envelope built with the ``clams envelop`` command (see
           :mod:`clams.envelop`), whose values are flattened by
           :func:`~clams.envelop.normalize_params`.

        In every case the values arrive as ``List[str]`` (the shape
        :meth:`~clams.app.ClamsApp._refine_params` consumes). A single value is
        recorded bare with the ``List`` wrapper stripped, multiple values as the
        serialized list, and an empty list skipped as unset (only an envelope
        such as ``{"x": []}`` produces one, guarding against an ``IndexError``
        on ``v[0]``).

        :param view: the view being signed
        :param parameters: raw runtime parameters as ``Dict[str, List[str]]``
        """
        for k, v in parameters.items():
            if len(v) == 0:
                continue
            elif len(v) == 1:
                view.metadata.add_parameter(k, v[0])
            else:
                view.metadata.add_parameter(k, str(v))

    def set_error_view(self, mmif: Union[str, dict, Mmif], **runtime_conf: List[str]) -> Mmif:
        """
        A method to record an error instead of annotation results in a new
        view appended to the input MMIF. Existing views are left untouched,
        including views from earlier runs of the same app. For logging
        purpose, the runtime parameters used when the error occurred must be
        passed as well.

        :param mmif: input MMIF object
        :param runtime_conf: parameters passed to annotate when the app encountered the error
        :return: An output MMIF with a new view with the error encoded in the view metadata
        """
        import traceback
        if isinstance(mmif, (bytes, str, dict)):
            mmif, runtime_conf = unwrap_if_envelope(mmif, runtime_conf)
            mmif = Mmif(mmif)
        error_view = mmif.new_view()
        self.sign_view(error_view, runtime_conf)
        exc_info = sys.exc_info()
        error_view.set_error(f'{exc_info[0]}: {exc_info[1]}',
                             '\t\n'.join(traceback.format_tb(exc_info[2])))
        return mmif
    
    record_error = set_error_view

    @staticmethod
    def validate_document_locations(mmif: Union[str, Mmif]) -> None:
        """
        Validate files encoded in the input MMIF.

        :param mmif: An input MMIF with zero or more :class:`~mmif.serialize.annotation.Document`
        :raises FileNotFoundError: When any of files is not found at its location
        """
        if isinstance(mmif, str):
            mmif = Mmif(mmif)
        for document in mmif.documents:
            loc = document.location
            if loc is not None and len(loc) > 0:
                p = urlparser.urlparse(loc)
                if p.scheme == 'file':
                    if os.path.exists(p.path):
                        raise FileNotFoundError(f'{document.id}: {loc}')
                # TODO (krim @ 12/15/20): with implementation of file checksum
                #  (https://github.com/clamsproject/mmif/issues/150) , here is a good place for additional check for
                #  file integrity

    @staticmethod
    def _cuda_memory_to_str(mem) -> str:
        mib = mem / (1024 * 1024)
        return f"{mib:.0f} MiB"  # No decimal places

    @staticmethod
    def _cuda_device_name_concat(name, mem):
        if type(mem) in (bytes, int):
            mem = ClamsApp._cuda_memory_to_str(mem)
        return f"{name}, With {mem}"

    def _get_profile_path(self, param_hash: str) -> pathlib.Path:
        """
        Get filesystem path for memory profile file.

        Profile files are stored in a per-app directory under user's cache.

        :param param_hash: Hash of parameters from :func:`mmif.utils.cli.describe.generate_param_hash`
        :return: Path to the profile file
        """
        # Sanitize app identifier for filesystem use
        app_id = str(self.metadata.identifier).replace('/', '-').replace(':', '-')
        cache_base = pathlib.Path(os.environ.get('XDG_CACHE_HOME', pathlib.Path.home() / '.cache'))
        cache_dir = cache_base / 'clams' / 'memory_profiles' / app_id
        return cache_dir / f"memory_{param_hash}.json"

    @staticmethod
    def _get_available_vram() -> int:
        """
        Get currently available VRAM in bytes (GPU-wide, across all processes).

        Uses nvidia-smi to get actual available memory, not just current process.

        :return: Available VRAM in bytes, or 0 if unavailable
        """
        try:
            import subprocess
            import shutil
            if shutil.which('nvidia-smi'):
                # Get free memory from nvidia-smi (reports GPU-wide, not per-process)
                result = subprocess.run(
                    ['nvidia-smi', '--query-gpu=memory.free', '--format=csv,noheader,nounits', '-i', '0'],
                    capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0 and result.stdout.strip():
                    free_mb = float(result.stdout.strip())
                    return int(free_mb * 1024 * 1024)  # Convert MB to bytes
        except Exception:
            pass

        # Fallback to torch (only sees current process memory)
        try:
            import torch
            if not torch.cuda.is_available():
                return 0

            device = torch.cuda.current_device()
            total = torch.cuda.get_device_properties(device).total_memory
            used = max(torch.cuda.memory_allocated(device),
                       torch.cuda.memory_reserved(device))
            return total - used
        except Exception:
            return 0

    def _record_vram_usage(self, parameters: dict, peak_bytes: int) -> None:
        """
        Record peak memory usage to profile file.

        Uses atomic write (temp + rename) to avoid corruption from
        concurrent writes. Only updates if new value is higher.

        Profile files are JSON containing:
        - peak_bytes: Peak VRAM usage by the torch process
        - parameters: Original parameters for human readability

        :param parameters: Request parameters (for hash and recording)
        :param peak_bytes: Measured peak VRAM usage
        """
        import json

        if peak_bytes <= 0:
            return

        param_hash = generate_param_hash(parameters)
        profile_path = self._get_profile_path(param_hash)

        try:
            profile_path.parent.mkdir(parents=True, exist_ok=True)

            # Check if we should update
            should_write = True
            if profile_path.exists():
                try:
                    existing_data = json.loads(profile_path.read_text())
                    existing = existing_data.get('peak_bytes', 0)
                    if peak_bytes <= existing:
                        should_write = False  # Existing value is sufficient
                    else:
                        self.logger.debug(
                            f"Updating peak memory for {param_hash}: "
                            f"{self._cuda_memory_to_str(existing)} -> {self._cuda_memory_to_str(peak_bytes)}"
                        )
                except (ValueError, IOError, json.JSONDecodeError):
                    pass  # Corrupted file, overwrite

            if should_write:
                # Prepare profile data with original parameters for readability
                # Filter out internal keys and non-serializable values
                clean_params = {
                    k: v for k, v in parameters.items()
                    if k != self._RAW_PARAMS_KEY and not k.startswith('#')
                }
                profile_data = {
                    'peak_bytes': peak_bytes,
                    'parameters': clean_params
                }

                # Atomic write: write to temp, then rename
                temp_path = profile_path.with_suffix('.tmp')
                temp_path.write_text(json.dumps(profile_data, indent=2))
                temp_path.rename(profile_path)  # Atomic on POSIX

                self.logger.info(
                    f"Recorded peak memory for {param_hash}: "
                    f"{self._cuda_memory_to_str(peak_bytes)}"
                )
        except Exception as e:
            self.logger.warning(f"Failed to record memory profile: {e}")

    @staticmethod
    def _profile_cuda_memory(func):
        """
        Decorator for profiling CUDA memory usage and managing VRAM availability.

        This decorator:
        1. Checks VRAM requirements before execution (if conditions met)
        2. Rejects requests if insufficient VRAM
        3. Records peak memory usage after execution
        4. Calls empty_cache() for cleanup

        :param func: The function to wrap (typically _annotate)
        :return: Decorated function that returns (result, cuda_profiler)
                 where cuda_profiler is dict with "<GPU_NAME>, <GPU_TOTAL_MEMORY>" keys
                 and dict values containing 'available_before' and 'peak' memory in bytes
        """
        def wrapper(*args, **kwargs):
            # Get the ClamsApp instance from the bound method
            app_instance = getattr(func, '__self__', None)

            cuda_profiler = {}
            torch_available = False
            cuda_available = False
            device_count = 0
            available_before = {}

            try:
                import torch
                torch_available = True
                cuda_available = torch.cuda.is_available()
                device_count = torch.cuda.device_count()
            except ImportError:
                pass

            # Capture available VRAM before execution and reset stats
            if torch_available and cuda_available:
                for device_id in range(device_count):
                    device_id_str = f'cuda:{device_id}'
                    # Get GPU-wide available memory via nvidia-smi
                    try:
                        import subprocess
                        import shutil
                        if shutil.which('nvidia-smi'):
                            result = subprocess.run(
                                ['nvidia-smi', '--query-gpu=memory.free',
                                 '--format=csv,noheader,nounits', '-i', str(device_id)],
                                capture_output=True, text=True, timeout=5
                            )
                            if result.returncode == 0 and result.stdout.strip():
                                free_mb = float(result.stdout.strip())
                                available_before[device_id] = int(free_mb * 1024 * 1024)
                            else:
                                # Fallback to torch (process-specific)
                                total = torch.cuda.get_device_properties(device_id_str).total_memory
                                allocated = torch.cuda.memory_allocated(device_id_str)
                                available_before[device_id] = total - allocated
                        else:
                            # Fallback to torch (process-specific)
                            total = torch.cuda.get_device_properties(device_id_str).total_memory
                            allocated = torch.cuda.memory_allocated(device_id_str)
                            available_before[device_id] = total - allocated
                    except Exception:
                        # Fallback to torch (process-specific)
                        total = torch.cuda.get_device_properties(device_id_str).total_memory
                        allocated = torch.cuda.memory_allocated(device_id_str)
                        available_before[device_id] = total - allocated
                # Reset peak memory stats for all devices
                torch.cuda.reset_peak_memory_stats('cuda')

            try:
                result = func(*args, **kwargs)

                # Record peak memory usage
                total_peak = 0
                if torch_available and cuda_available and device_count > 0:
                    for device_id in range(device_count):
                        device_id_str = f'cuda:{device_id}'
                        peak_memory = torch.cuda.max_memory_allocated(device_id_str)
                        total_peak = max(total_peak, peak_memory)
                        gpu_name = torch.cuda.get_device_name(device_id_str)
                        gpu_total_memory = torch.cuda.get_device_properties(device_id_str).total_memory
                        cuda_profiler[gpu_name] = {
                            'total': gpu_total_memory,
                            'available_before': available_before.get(device_id, 0),
                            'peak': peak_memory
                        }

                    # Record peak memory for future requests (if GPU app)
                    app_metadata = getattr(app_instance, 'metadata', None)
                    gpu_app = getattr(app_metadata, 'est_gpu_mem_min', 0) > 0
                    if app_instance is not None and gpu_app and total_peak > 0:
                        app_instance._record_vram_usage(kwargs, total_peak)

                return result, cuda_profiler
            finally:
                if torch_available and cuda_available:
                    torch.cuda.empty_cache()

        return wrapper

    @staticmethod
    @contextmanager
    def open_document_location(document: Union[str, Document], opener: Any = open, **openerargs):
        """
        A context-providing file opener. A user can provide their own opener
        class/method and parameters. By default, with will use python built-in
        `open` to open the location of the document.

        :param document: A :class:`~mmif.serialize.annotation.Document` object that has ``location``
        :param opener: A Python class or method that can be used to open a file (e.g. `PIL.Image <https://pillow.readthedocs.io/en/stable/reference/Image.html>`_ for an image file)
        :param openerargs: Parameters that are passed to the ``opener``
        :return:
        """
        if isinstance(document, str):
            document = Document(document)
        if document.location is not None and len(document.location) > 0:
            p = urlparser.urlparse(document.location)
            if p.scheme == 'file':
                if os.path.exists(p.path):
                    if 'mode' not in openerargs and document.at_type == DocumentTypes.TextDocument:
                        openerargs['mode'] = 'r'
                    document_file = opener(p.path, **openerargs)
                    try:
                        yield document_file
                    finally:
                        document_file.close()
                else:
                    raise FileNotFoundError(p.path)


# TODO (krim @ 05/28/26): maybe we should consider implementing
# autodoc-based auto documentation export (e.g., ``automethod`` for
# methods and a small Sphinx extension to render
# ``promptable_parameters`` into the parameter table), instead of the
# current hand-authored ``documentation/app-baseclasses.rst``.
class ClamsPromptableApp(ClamsApp):
    """
    Base class for CLAMS apps that wrap a promptable model (an LLM or
    other multimodal model, local or remote). Standardizes the runtime
    parameter surface (prompt, generation hyperparameters, parallelism
    control) and provides helpers for building chat conversations and
    persisting model responses into MMIF.

    The standardized parameters are listed in
    :py:attr:`promptable_parameters` and added to an app's metadata via
    :py:meth:`inject_promptable_parameters`. Promptable-app developers
    MUST call that helper at the end of their ``appmetadata()`` function
    in ``metadata.py``. The reservation rule (these parameter names are
    SDK-managed and apps cannot redeclare them) is enforced implicitly
    via :py:meth:`AppMetadata.add_parameter`'s existing duplicate-name
    check.

    Inference is performed by :py:meth:`generate`, which subclasses MUST
    implement. The base class provides:

    * :py:meth:`inject_promptable_parameters` : adds the SDK-managed
      parameter set to ``AppMetadata``
    * :py:meth:`build_conversation` : assembles a chat-template-compatible
      message list from a prompt plus optional images/audios
    * :py:meth:`chunk_tasks` : caps images per prompt by splitting
      :class:`PromptTask`\\ s (``maxImagesPerPrompt``)
    * :py:meth:`generate_batched` : runs :py:meth:`generate` in batches
      of at most ``parallelPrompts`` prompts, reporting through
      :py:meth:`report_progress`
    * :py:meth:`response_to_grounded_textdocument` : persists a
      generated response into a view as ``TextDocument`` +
      ``Alignment`` (+ optional ``origins`` / ``origination``)
    * an opt-in ``model`` parameter for apps whose models are pinned in
      ``analyzer_versions`` (used by the HF and GGUF backends); once it
      is added, parameter refinement records the pinned revision as
      ``<model id>@<revision>`` in the view's ``appConfiguration``
    """

    #: SDK-managed runtime parameters injected into every promptable app.
    #: These names are reserved; apps cannot redeclare them with
    #: customized specs.
    promptable_parameters: List[Dict[str, Any]] = [
        {
            'name': 'prompt', 'type': 'string', 'multivalued': True,
            'description':
                'User prompt(s) sent to the model. A single value runs as a '
                'one-shot generation. A multi-value list is interpreted as a '
                'multi-turn static prompt; see ``promptMode`` for how turns '
                'are assembled.',
        },
        {
            'name': 'systemPrompt', 'type': 'string', 'default': '',
            'description':
                'Optional system-role text prepended to the conversation. '
                'Empty by default.',
        },
        {
            'name': 'promptMode', 'type': 'string',
            'choices': ['user-only', 'turn-taking'],
            'default': 'turn-taking',
            'description':
                'How to interpret a multi-value ``prompt`` list. '
                'Has no effect when ``prompt`` has a single value. '
                'For semantics of each choice and worked examples, see '
                'https://clams.ai/clams-python/app-baseclasses.html#promptable-multiturn',
        },
        {
            'name': 'maxNewTokens', 'type': 'integer', 'default': 512,
            'description':
                'Maximum number of new tokens generated per inference call. '
                'Forwarded to the backend\'s ``generate``-equivalent. Larger '
                'values grow the KV cache linearly and increase GPU memory '
                'usage; reduce if VRAM is constrained.',
        },
        {
            'name': 'useReasoning', 'type': 'boolean', 'default': False,
            'description':
                'Request the model\'s reasoning ("thinking") mode. Off by '
                'default. Honored only by apps whose backing model has a '
                'distinct reasoning mode; apps without one ignore it. When '
                'honored and enabled, the reasoning trace is split from the '
                'answer and stored in the ``modelReasoningTrace`` property of '
                'the output ``TextDocument`` (kept out of the document text). '
                'Reasoning is markedly slower and far more token-hungry: the '
                'whole trace is generated before the answer and drawn from the '
                'same budget capped by ``maxNewTokens``, so raise '
                '``maxNewTokens`` substantially (thousands of tokens, not '
                'hundreds) when enabling this, or the trace may consume the '
                'entire budget and the answer be truncated or empty. Small '
                'reasoning models (as a rule of thumb, roughly 4B parameters '
                'and under) are especially prone to non-terminating "thinking '
                'loops" that exhaust the budget without producing an answer; '
                'validate termination per model before relying on it.',
        },
        {
            'name': 'temperature', 'type': 'number', 'default': 0.0,
            'description':
                'Sampling temperature. The default ``0.0`` selects '
                'deterministic / greedy decoding for maximum reproducibility; '
                'override for sampled generation.',
        },
        {
            'name': 'topP', 'type': 'number', 'default': 1.0,
            'description':
                'Nucleus-sampling cumulative probability cutoff. Only '
                'meaningful when ``temperature`` is greater than 0.',
        },
        {
            'name': 'topK', 'type': 'integer', 'default': 50,
            'description':
                'Top-K sampling cutoff. Only meaningful when ``temperature`` '
                'is greater than 0.',
        },
        {
            'name': 'parallelPrompts', 'type': 'integer', 'default': 1,
            'description':
                'Number of independent prompts the app runs in parallel '
                '(stacks into a single forward pass). The *size* of each '
                'prompt (how many images, how long the system/user text '
                'is, etc.) is NOT regulated by this parameter; that is '
                'each app\'s responsibility. Prompt count and per-prompt '
                'content size combine multiplicatively for GPU memory, '
                'so the two can blow up together. Catastrophic example: '
                '``tfSamplingMode=all`` on a TimeFrame without '
                '``targets`` expands that TF into one image per '
                'native-FPS frame (300 images for a 10-second TF at '
                '30fps); ``parallelPrompts=4`` then runs 4 such prompts '
                'in one forward pass (~1200 images), guaranteed OOM. '
                'Keep at ``1`` on memory-tight setups; raise only when '
                'per-prompt content is small and bounded.',
        },
        {
            'name': 'maxImagesPerPrompt', 'type': 'integer', 'default': 0,
            'description':
                'Maximum number of images the app bundles into a single '
                'prompt (one generation, one output TextDocument). ``0`` '
                'means no limit, so all images for a TimeFrame go into one '
                'prompt and yield one TextDocument. With a positive N, the '
                'app splits a TimeFrame whose frames exceed N into '
                'consecutive groups of at most N; each group produces its '
                'own TextDocument aligned to the same TimeFrame and grounded '
                'to its own source TimePoints via ``origins``. This bounds '
                'GPU memory for long dynamic scenes. The value is '
                'operator-set, so the number of output TextDocuments is '
                'deterministic and does not vary by GPU. Composes with '
                'the number of prompts the backend runs together '
                '(``parallelPrompts`` in apps that offer it).',
        },
        {
            'name': 'imagesPerPromptMode', 'type': 'string',
            'choices': [m.value for m in ImagesPerPromptMode],
            'default': ImagesPerPromptMode.MAX.value,
            'description':
                'How the images of a TimeFrame that exceeds '
                '``maxImagesPerPrompt`` are spread over its prompts. Has '
                'no effect when ``maxImagesPerPrompt`` is ``0``. Both '
                'choices produce the same number of prompts. "max" fills '
                'each prompt to the cap and puts the remainder in the '
                'last one (33 images at a cap of 32 give 32 and 1). '
                '"balanced" spreads the images evenly, so prompt sizes '
                'differ by at most one (33 images at a cap of 32 give 17 '
                'and 16).',
        },
    ]

    @staticmethod
    def inject_promptable_parameters(metadata: AppMetadata) -> None:
        """
        Add the SDK-managed promptable parameters to ``metadata``. Call
        this at the end of your app's ``appmetadata()`` function in
        ``metadata.py`` if your app subclasses
        :py:class:`ClamsPromptableApp`.

        The reservation rule is enforced implicitly: if the app had
        already called ``metadata.add_parameter('prompt', ...)`` (or
        any other promptable name) before this helper, the helper's own
        ``add_parameter`` call will trip the existing duplicate-name
        ``ValueError`` in :py:meth:`AppMetadata.add_parameter`.

        :param metadata: the :class:`AppMetadata` instance being built
        """
        for param in ClamsPromptableApp.promptable_parameters:
            metadata.add_parameter(**param)

    def __init__(self):
        # ``ClamsApp.__init__`` loads the app's ``metadata.py``, which
        # is expected to have already called
        # ``inject_promptable_parameters()`` from inside
        # ``appmetadata()``. The parent ``__init__`` then iterates
        # ``self.metadata.parameters`` to populate
        # ``annotate_param_spec`` and build the caster, so the
        # promptable parameters are already covered by the time we land
        # here. We only validate that the helper was actually called.
        super().__init__()
        declared = {p.name for p in self.metadata.parameters}
        expected = {p['name'] for p in self.promptable_parameters}
        missing = expected - declared
        if missing:
            raise ValueError(
                f"Promptable parameters {sorted(missing)} are missing "
                f"from the app metadata. Promptable apps must call "
                f"``ClamsPromptableApp.inject_promptable_parameters("
                f"metadata)`` inside their ``appmetadata()`` function "
                f"in ``metadata.py``."
            )

    @abstractmethod
    def generate(
            self,
            prompt: List[str],
            system_prompt: str = '',
            images: Optional[List[List[Any]]] = None,
            audios: Optional[List[List[Any]]] = None,
            prompt_mode: str = 'turn-taking',
            **generation_params,
    ) -> List[str]:
        """
        Run N independent prompts in one inference call and return N
        outputs. Subclasses MUST implement this.

        Each inner list of ``images`` / ``audios`` is the bundled
        multimodal content for ONE prompt -- the model sees those
        items as one composite input and produces one output. The
        outer list spans N prompts processed in parallel (when the
        backend supports it; sequentially otherwise).

        * Single-prompt call: ``images=[[img1, img2]]`` -> one output
          (composite over the two bundled images).
        * Per-input broadcast: ``images=[[img1], [img2], [img3]]`` ->
          three outputs (one per image). Caller assembles the
          singleton-wrap shape.
        * Multimodal pair: ``images=[[img1]], audios=[[au1]]`` -> one
          output. When both ``images`` and ``audios`` are given they
          must have the same outer length; index ``i`` of each pairs
          into prompt ``i``.

        :param prompt: a ``List[str]`` of prompt turns. A
            single-element list is one-shot. A multi-element list is
            multi-turn and is assembled according to ``prompt_mode``.
        :param system_prompt: optional system-role text prepended to
            the conversation. Applies to every prompt in the batch.
        :param images: optional ``List[List[Any]]`` -- N groups, one
            per prompt; each inner list is the bundled images for that
            prompt.
        :param audios: optional ``List[List[Any]]`` -- N groups, one
            per prompt; each inner list is the bundled audio clips
            for that prompt.
        :param prompt_mode: ``"turn-taking"`` (default) or
            ``"user-only"``; see :py:attr:`promptable_parameters`.
        :param generation_params: any additional backend-specific
            generation kwargs (``maxNewTokens``, ``temperature``,
            ``topP``, ``topK``, etc.).
        :return: a ``List[str]`` with one entry per prompt in the
            batch. For ``prompt_mode='user-only'`` multi-turn, each
            prompt's entry is the assistant's final reply across its
            N user turns.
        :rtype: List[str]
        """
        raise NotImplementedError

    def build_conversation(
            self,
            prompt: Union[str, List[str], List[dict]],
            system_prompt: str = '',
            images: Optional[List[Any]] = None,
            audios: Optional[List[Any]] = None,
            prompt_mode: str = 'turn-taking',
    ) -> Union[List[dict], List[List[dict]]]:
        """
        Build a chat-template-compatible message list.

        :param prompt: a plain string, a ``List[str]`` of prompt turns,
            or a pre-built ``List[dict]`` of role/content message
            objects (returned as-is; pass-through for advanced
            callers that constructed the conversation themselves).
        :param system_prompt: if non-empty, prepended as a
            system-role message.
        :param images: optional list of image inputs to include in the
            (final) user turn's content. Each appears as a
            ``{'type': 'image', 'image': <input>}`` entry.
        :param audios: optional list of audio inputs to include in the
            (final) user turn's content. Each appears as a
            ``{'type': 'audio', 'audio': <input>}`` entry.
        :param prompt_mode: ``"turn-taking"`` (default) or
            ``"user-only"``. Only meaningful when ``prompt`` is a
            multi-element list; ignored otherwise. See
            :py:attr:`promptable_parameters` for semantics.

        :returns:
            * For single-shot prompts (string or single-element list)
              and for multi-element ``turn-taking`` mode: a single
              ``List[dict]`` of role/content messages, ready to feed
              to a chat-template applier (e.g.,
              ``processor.apply_chat_template``).
            * For multi-element ``user-only`` mode: a
              ``List[List[dict]]`` of N progressively-extending
              conversation prefixes, one per user turn. Each prefix
              ends in a user turn; assistant turns between users are
              stored with ``content=None`` as placeholders for the
              caller to fill in with successive generation results.

        Subclasses may override to access model-specific state
        (``self.processor``, ``self.tokenizer``, etc.) during
        formatting; the base implementation is back-end-agnostic.
        """
        # Pass-through for pre-built message lists.
        if isinstance(prompt, list) and prompt and all(
                isinstance(p, dict) for p in prompt):
            return cast(List[dict], prompt)

        # Normalize to List[str].
        if isinstance(prompt, str):
            prompts = [prompt]
        else:
            prompts = cast(List[str], list(prompt))

        if len(prompts) == 1:
            return self._build_single_turn(
                prompts[0], system_prompt, images, audios)

        if prompt_mode == 'turn-taking':
            return self._build_turn_taking(
                prompts, system_prompt, images, audios)
        if prompt_mode == 'user-only':
            return self._build_user_only(
                prompts, system_prompt, images, audios)
        raise ValueError(
            f"Unknown prompt_mode: {prompt_mode!r}. "
            f"Expected 'turn-taking' or 'user-only'.")

    @staticmethod
    def _make_user_content(text, images=None, audios=None):
        """Build the content list for a user-role message."""
        content = []
        if images:
            for img in images:
                content.append({'type': 'image', 'image': img})
        if audios:
            for au in audios:
                content.append({'type': 'audio', 'audio': au})
        content.append({'type': 'text', 'text': text})
        return content

    def _build_single_turn(self, text, system_prompt, images, audios):
        messages = []
        if system_prompt:
            messages.append({'role': 'system', 'content': system_prompt})
        messages.append({
            'role': 'user',
            'content': self._make_user_content(text, images, audios),
        })
        return messages

    def _build_turn_taking(self, prompts, system_prompt, images, audios):
        """
        Alternating user/assistant turns; one inference call.
        Even indices in ``prompts`` are user turns, odd indices are
        pre-written assistant exemplars. Images/audios (if any) are
        attached to the final user turn (the actual query).
        """
        messages = []
        if system_prompt:
            messages.append({'role': 'system', 'content': system_prompt})
        # index of the final user turn (the last even index)
        last_user_idx = (len(prompts) - 1) - ((len(prompts) - 1) % 2)
        for i, text in enumerate(prompts):
            role = 'user' if i % 2 == 0 else 'assistant'
            if role == 'user':
                attach_media = (i == last_user_idx)
                content = self._make_user_content(
                    text,
                    images if attach_media else None,
                    audios if attach_media else None,
                )
                messages.append({'role': 'user', 'content': content})
            else:
                messages.append({'role': 'assistant', 'content': text})
        return messages

    def _build_user_only(self, prompts, system_prompt, images, audios):
        """
        N progressively-extending conversation prefixes, one per user
        turn. Assistant slots between users have ``content=None`` as
        placeholders for the caller's successive generation results.
        """
        convs: List[List[dict]] = []
        base: List[dict] = []
        if system_prompt:
            base.append({'role': 'system', 'content': system_prompt})
        for i, text in enumerate(prompts):
            # First user turn carries the images/audios (the initial query);
            # subsequent user turns are text-only.
            user_content = self._make_user_content(
                text,
                images if i == 0 else None,
                audios if i == 0 else None,
            )
            base.append({'role': 'user', 'content': user_content})
            # Snapshot the conversation as it stands at the start of
            # the i-th generation call. Shallow-copy each message so
            # later in-place edits (e.g., filling in the assistant
            # placeholder) don't retroactively mutate earlier
            # snapshots.
            convs.append([dict(m) for m in base])
            if i < len(prompts) - 1:
                base.append({'role': 'assistant', 'content': None})
        return convs

    def generate_batched(
            self,
            prompt: List[str],
            system_prompt: str = '',
            images: Optional[List[List[Any]]] = None,
            audios: Optional[List[List[Any]]] = None,
            prompt_mode: str = 'turn-taking',
            parallel_prompts: int = 1,
            **generation_params,
    ) -> List[str]:
        """
        Run N prompts through :py:meth:`generate` in batches of at most
        ``parallel_prompts`` prompts per call, and return N outputs in
        input order. Apps typically pass the ``parallelPrompts`` runtime
        parameter as ``parallel_prompts``.

        The arguments other than ``parallel_prompts`` have the same
        meaning as in :py:meth:`generate` and are forwarded to it. A
        text-only call (``images`` and ``audios`` both ``None``) is one
        prompt and runs as a single :py:meth:`generate` call.

        Progress is reported through :py:meth:`report_progress`: once
        before the first batch and once after each batch.

        :param parallel_prompts: maximum number of prompts per
            :py:meth:`generate` call.
        :returns: one output per prompt, in input order.
        :rtype: List[str]
        :raises ValueError: if ``parallel_prompts`` is less than 1, or if
            ``images`` and ``audios`` are both given with different outer
            lengths.
        """
        if parallel_prompts < 1:
            raise ValueError(
                f"parallel_prompts must be at least 1; "
                f"got {parallel_prompts}.")
        if images is not None and audios is not None \
                and len(images) != len(audios):
            raise ValueError(
                f"images and audios must have the same outer length "
                f"when both are given; got "
                f"{len(images)} vs {len(audios)}.")
        groups = images if images is not None else audios
        if groups is None:
            self.report_progress(0, 1)
            outputs = self.generate(
                prompt, system_prompt=system_prompt,
                prompt_mode=prompt_mode, **generation_params)
            self.report_progress(1, 1)
            return outputs
        total = len(groups)
        outputs = []
        self.report_progress(0, total)
        for start in range(0, total, parallel_prompts):
            end = start + parallel_prompts
            outputs.extend(self.generate(
                prompt, system_prompt=system_prompt,
                images=images[start:end] if images is not None else None,
                audios=audios[start:end] if audios is not None else None,
                prompt_mode=prompt_mode, **generation_params))
            self.report_progress(min(end, total), total)
        return outputs

    def report_progress(self, done: int, total: int) -> None:
        """
        Receive generation progress from :py:meth:`generate_batched`,
        which calls this once with ``done=0`` before the first batch and
        once after each batch. The default implementation writes one
        INFO log line. Override to report differently (another log
        level or wording, a progress bar) or to stay silent.

        The app instance serves all requests, so an override that keeps
        state on ``self`` between calls is shared by concurrent
        requests.

        :param done: number of prompts generated so far.
        :param total: number of prompts in this
            :py:meth:`generate_batched` call.
        """
        self.logger.info(f"Generated {done}/{total} prompts")

    @staticmethod
    def chunk_tasks(
            tasks: List[PromptTask],
            max_images: int,
            mode: Union[str, ImagesPerPromptMode] = ImagesPerPromptMode.MAX,
    ) -> List[PromptTask]:
        """
        Split each task with more than ``max_images`` images into
        consecutive tasks of at most ``max_images`` images, chunking
        ``origins`` in step and keeping ``source``. Tasks at or under the
        cap pass through unchanged, and task order is preserved. Apps
        typically pass the ``maxImagesPerPrompt`` and
        ``imagesPerPromptMode`` runtime parameters as ``max_images`` and
        ``mode``.

        Each resulting task yields one response and one ``TextDocument``,
        so an over-cap TimeFrame produces several ``TextDocument``\\ s
        aligned to the same ``source``, each grounded to its own
        ``origins``.

        :param tasks: the tasks to split.
        :param max_images: maximum number of images per task. ``0`` means
            no cap.
        :param mode: how the images of an over-cap task are spread over
            its chunks; see :class:`ImagesPerPromptMode`.
        :returns: the capped tasks, in order.
        :rtype: List[PromptTask]
        :raises ValueError: if ``max_images`` is negative or ``mode`` is
            not a valid :class:`ImagesPerPromptMode`.
        """
        mode = ImagesPerPromptMode(mode)
        if max_images < 0:
            raise ValueError(
                f"max_images must be 0 (no cap) or positive; "
                f"got {max_images}.")
        if max_images == 0:
            return list(tasks)
        capped: List[PromptTask] = []
        for task in tasks:
            n_images = len(task.images)
            if n_images <= max_images:
                capped.append(task)
                continue
            n_chunks = -(-n_images // max_images)
            if mode is ImagesPerPromptMode.BALANCED:
                size, n_larger = divmod(n_images, n_chunks)
                sizes = ([size + 1] * n_larger
                         + [size] * (n_chunks - n_larger))
            else:
                sizes = [max_images] * (n_chunks - 1)
                sizes.append(n_images - sum(sizes))
            start = 0
            for size in sizes:
                end = start + size
                capped.append(PromptTask(
                    images=task.images[start:end],
                    origins=task.origins[start:end],
                    source=task.source))
                start = end
        return capped

    def response_to_grounded_textdocument(
            self,
            view: View,
            source: str,
            response: str,
            origins: Optional[List[str]] = None,
            origination: Optional[str] = None,
            reasoning_trace: Optional[str] = None,
    ) -> Tuple[Any, Any]:
        """
        Persist a single LLM text response into a view. Writes one
        ``TextDocument`` (containing the response) plus possible
        grounding via an ``Alignment`` annotation and ``origins`` /
        ``origination`` properties on the TD. The TD also inherits the
        ``document`` of its ``source`` annotation, so it records which
        medium the response describes.

        The two grounding link kinds are semantically distinct:

        * ``source`` is the *coarse* cross-modal grounding -- the
          single annotation id that the response is anchored to.
          Written into the new ``Alignment`` (``source -> td``).
          Typical value: the parent ``TimeFrame`` for a
          captioning/OCR app.
        * ``origins`` are the *finer* derivation grounding -- a list
          of annotation ids the response was specifically derived
          from (e.g. the ``TimePoint``\\s whose frames were fed to
          the model). Written into ``TextDocument.origins``. See
          https://clams.ai/clams-vocabulary/Document for vocabulary
          semantics.

        :param view: the :class:`View` to write into. The caller is
            responsible for having called
            :meth:`View.new_contain` for ``TextDocument`` and
            ``Alignment`` first if needed.
        :param source: ``id`` of the annotation to record as the
            cross-modal anchor of the response (see above).
        :param response: the text to store as the TextDocument's
            value. Typically the model's generated answer, but the
            caller MAY pass a post-processed form (e.g. with a
            reasoning block stripped, whitespace trimmed, or otherwise
            reformatted); this method stores whatever it is given,
            verbatim, as the ``text``.
        :param origins: optional list of ``id``\\s of annotations the
            response was *derived* from. Must be paired with
            ``origination``.
        :param origination: nature of the derivation, written to
            ``TextDocument.origination``. Accepted values per the
            vocabulary include ``'derived'``, ``'transcription'``,
            ``'topologically-identical'``. Must be paired with
            ``origins``.
        :param reasoning_trace: optional model-side reasoning trace
            (a chain-of-thought / scratchpad string, NOT a Python
            traceback). When non-``None``, it is stored on the
            returned TextDocument as the ``modelReasoningTrace``
            property, kept OUT of the ``text`` (which holds whatever
            ``response`` the caller passed). The point is separation,
            not any claim about the ``text`` being verbatim: storing a
            trace adds no annotation and no new type, so the type-level
            output shape is identical whether or not a trace is stored.
            Pass ``None`` (the default) to store no trace. The property
            name is provisional pending the
            vocabulary convention (clamsproject/clams-vocabulary#11).
        :return: ``(TextDocument, Alignment)`` tuple of the new
            annotations.
        :raises ValueError: if exactly one of ``origins`` /
            ``origination`` is set (they must be supplied together or
            both omitted), or if the ``source`` annotation carries no
            ``document`` to ground the response to (a malformed input).
        :raises KeyError: if ``source`` does not resolve to an
            annotation in the MMIF.
        """
        if bool(origins) != bool(origination):
            raise ValueError(
                "`origins` and `origination` must be supplied together "
                "or both omitted; got "
                f"origins={origins!r}, origination={origination!r}."
            )
        td = view.new_textdocument(text=response)
        # Ground the TextDocument to the medium it describes: copy `document`
        # from the source annotation (e.g. the parent TimeFrame's video) onto
        # the TD, so it records which document the response pertains to. A
        # grounded response must be traceable to a document, so a source that
        # carries no `document` means the upstream MMIF is malformed -- raise
        # rather than silently drop the grounding.
        source_ann = view._parent_mmif[source]
        source_doc = source_ann.get_property('document')
        if not source_doc:
            raise ValueError(
                f"source annotation {source!r} has no `document` property to "
                f"ground the response to; the input MMIF is malformed."
            )
        td.add_property('document', source_doc)
        if origins:
            td.add_property('origins', origins)
            td.add_property('origination', origination)
        align = view.new_annotation(
            AnnotationTypes.Alignment,
            source=source,
            target=td.id,
        )
        if reasoning_trace is not None:
            # Store the trace as a property on the TD rather than a separate
            # document: keeps the type-level output shape invariant (same
            # annotation, same `contains`, same graph) whether or not a trace is
            # present -- a strict enrichment, independent of whatever `response`
            # the caller put in `text`. Property name provisional pending
            # clamsproject/clams-vocabulary#11.
            td.add_property('modelReasoningTrace', reasoning_trace)
        return td, align

    @staticmethod
    def split_tagged_reasoning_trace(
            text: str,
            open_tag: str = '<think>',
            close_tag: str = '</think>',
            assume_open: bool = False,
    ) -> Tuple[str, Optional[str]]:
        """
        Split a reasoning model's output into ``(answer, trace)`` for the
        inline XML-tag style: a reasoning block delimited by ``open_tag`` /
        ``close_tag`` (default ``<think>`` / ``</think>``), e.g. as emitted
        by DeepSeek-R1 or Qwen3.5.

        Prefilled opening tags: some chat templates inject the OPENING tag
        into the prompt when reasoning is enabled (Qwen3.5 does this), so the
        decoded output carries only the CLOSING tag -- the model never emits
        the opener. Pass ``assume_open=True`` in that situation (typically
        wired to the app's reasoning toggle) so the trace is still recovered.
        The cases:

        * close tag present: ``answer`` is the text after it; ``trace`` is the
          text between the tags, or everything before the close tag when the
          opening tag is absent (prefilled).
        * close tag absent, ``assume_open=True``: the output is unterminated
          reasoning (e.g. the trace overran ``maxNewTokens`` before closing) --
          there is no answer, so returns ``('', text.strip())``.
        * close tag absent, ``assume_open=False`` (default): treated as a
          plain, non-reasoning answer -- returns ``(text.strip(), None)``.

        Only the inline-tag style is handled; models that isolate reasoning in
        a separate token-delimited channel (e.g. gpt-oss, Gemma) need their own
        parsing in the app when their channel markers are stripped from the
        decoded text. With :class:`ClamsGGUFPromptableApp`, llama-server keeps
        the markers in the text, so Gemma 4's trace splits with
        ``open_tag='<|channel>thought'`` and ``close_tag='<channel|>'``.

        :param text: raw decoded model output.
        :param open_tag: opening marker of the inline reasoning block.
        :param close_tag: closing marker of the inline reasoning block.
        :param assume_open: treat the text as the body of a reasoning block
            whose opening tag was prefilled into the prompt, so a missing close
            tag means unterminated reasoning (empty answer) rather than a plain
            answer.
        :return: ``(answer, trace_or_None)``.
        """
        ci = text.rfind(close_tag)
        if ci == -1:
            return ('', text.strip()) if assume_open else (text.strip(), None)
        answer = text[ci + len(close_tag):].strip()
        oi = text.find(open_tag)
        if oi != -1 and oi < ci:
            trace = text[oi + len(open_tag):ci].strip()
        elif assume_open:
            # opening tag was prefilled into the prompt (not generated), so the
            # trace is everything up to the close tag
            trace = text[:ci].strip()
        else:
            trace = None
        return answer, trace

    # ``model`` parameter for apps whose models are pinned in
    # ``metadata.analyzer_versions`` (model id --> immutable reference,
    # e.g. a Hugging Face commit hash). Opt-in: only apps that call
    # ``_add_model_parameter`` get the parameter, and ``_refine_params``
    # touches a ``model`` value only when it is a key of
    # ``analyzer_versions``.

    @staticmethod
    def _add_model_parameter(metadata: AppMetadata, helper_name: str,
                             id_kind: str, description: str) -> None:
        """
        Add a ``model`` runtime parameter whose choices are the keys of
        ``metadata.analyzer_versions``. A singleton family defaults to
        its only member; a multi-member family has no default. Called
        by backend helpers such as
        :py:meth:`ClamsHFPromptableApp.inject_promptable_parameters`.

        :param metadata: the :class:`AppMetadata` being built.
        :param helper_name: name of the calling helper, for the error
            message.
        :param id_kind: what a key is (e.g. ``'HF model id'``), for the
            error message.
        :param description: description of the ``model`` parameter.
        :raises ValueError: if ``metadata.analyzer_versions`` is
            missing or empty.
        """
        analyzer_versions = metadata.analyzer_versions or {}
        if not analyzer_versions:
            raise ValueError(
                f"{helper_name} "
                f"requires ``metadata.analyzer_versions`` to be a "
                f"non-empty dict ({id_kind} -> commit hash). Set "
                f"it on the ``AppMetadata`` constructor call before "
                f"invoking this helper.")
        choices: List[real_valued_primitives] = list(
            analyzer_versions.keys())
        default = choices[0] if len(choices) == 1 else None
        metadata.add_parameter(
            name='model',
            type='string',
            choices=choices,
            default=default,
            multivalued=False,
            description=description,
        )

    def _check_model_family(self, helper_name: str,
                            id_kind: str) -> Dict[str, str]:
        """
        Validate at app init that ``analyzer_versions`` is declared and
        that the ``model`` parameter was injected. Backends that require
        pinned models call this from ``__init__``.

        :return: ``self.metadata.analyzer_versions``.
        :raises ValueError: if either is missing.
        """
        cls_name = type(self).__name__
        metadata = self.metadata
        analyzer_versions = metadata.analyzer_versions
        if not analyzer_versions:
            raise ValueError(
                f"{cls_name} must declare ``analyzer_versions`` in "
                f"``metadata.py`` as a non-empty Dict[str, str] "
                f"mapping {id_kind} to pinned commit "
                f"hashes (7-char abbreviation is sufficient). This is "
                f"required for reproducibility: an unpinned download "
                f"silently floats on whatever ``main`` points at and "
                f"cannot be reproduced. Singleton families (one "
                f"entry) are fine; multi-model families list every "
                f"member.")
        if 'model' not in {p.name for p in metadata.parameters}:
            raise ValueError(
                f"{cls_name} must call "
                f"``{helper_name}"
                f"(metadata)`` (the override that also adds the "
                f"``model`` parameter) inside ``appmetadata()`` in "
                f"``metadata.py``; calling "
                f"``ClamsPromptableApp.inject_promptable_parameters`` "
                f"directly skips the ``model`` parameter and trips "
                f"this check.")
        return analyzer_versions

    def _refine_params(self, **runtime_params):
        """
        Refine as :py:meth:`ClamsApp._refine_params` does, then expand a
        ``model`` value that is a key of ``analyzer_versions`` to
        ``<model id>@<revision>``, so the resolved revision lands in
        ``view.metadata.appConfiguration['model']``. Other ``model``
        values (e.g. a remote API's model name) are left as they are.
        """
        refined = super()._refine_params(**runtime_params)
        model_id = refined.get('model')
        if isinstance(model_id, str) and '@' not in model_id:
            revision = (self.metadata.analyzer_versions or {}).get(model_id)
            if revision is not None:
                refined['model'] = f"{model_id}@{revision}"
        return refined

    def _split_model_ref(self, model_ref: str) -> Tuple[str, str]:
        """
        Parse ``<model id>@<revision>`` or a raw ``<model id>`` (whose
        revision is looked up in ``analyzer_versions``) into
        ``(model_id, revision)``.

        :raises KeyError: if a raw model id is not in
            ``analyzer_versions``.
        """
        if '@' in model_ref:
            model_id, _, revision = model_ref.rpartition('@')
            return model_id, revision
        return model_ref, (self.metadata.analyzer_versions or {})[model_ref]


class ClamsHFPromptableApp(ClamsPromptableApp):
    """
    Base class for promptable CLAMS apps backed by a local
    HuggingFace ``transformers`` model. Layers HF-specific inference
    plumbing on top of :class:`ClamsPromptableApp`: model loading
    via :func:`clams.backends.hf.load_hf_model`, and a concrete
    :py:meth:`generate` implementation that runs N independent
    prompts in one HF forward pass via the standard
    chat-template -> ``model.generate`` -> ``batch_decode`` pipeline.

    Concrete subclasses declare the model class via :py:attr:`MODEL_CLS`
    plus a handful of optional dtype/padding hints, and the family of
    pinned model revisions via ``analyzer_versions`` in
    ``metadata.py``. The SDK auto-derives a ``model`` runtime
    parameter (choices = keys of ``analyzer_versions``), and the dev's
    ``_annotate`` calls :py:meth:`load_model` to (lazily) load the
    requested family member. Singleton families (one entry in
    ``analyzer_versions``) eagerly pre-load in ``__init__`` so
    single-model apps preserve warm-start semantics. Example::

        class MyVLMCaptioner(ClamsHFPromptableApp):
            MODEL_CLS = AutoModelForImageTextToText
            DTYPE = torch.bfloat16
            PADDING_SIDE = 'left'

            # In metadata.py:
            #     analyzer_versions={
            #         "HuggingFaceTB/SmolVLM2-2.2B-Instruct": "482adb5",
            #     }
            # plus a call to
            # ClamsHFPromptableApp.inject_promptable_parameters(metadata).

            def _annotate(self, mmif, **parameters):
                self.load_model(parameters['model'])
                # ... self.generate(prompt, images=image_groups, ...)
                # ... self.response_to_grounded_textdocument(...)
                ...

    Requires the ``[hf]`` extra (``pip install clams-python[hf]``).
    """

    #: ``transformers`` model class (e.g.
    #: :class:`~transformers.AutoModelForImageTextToText`,
    #: :class:`~transformers.AutoModelForCausalLM`). Subclasses MUST
    #: set this.
    MODEL_CLS: Optional[Any] = None
    #: ``transformers`` processor / tokenizer / feature-extractor
    #: class. Defaults to :class:`~transformers.AutoProcessor` (set
    #: by :func:`clams.backends.hf.load_hf_model` when ``None``).
    PROCESSOR_CLS: Optional[Any] = None
    #: Torch dtype for the model (e.g. ``torch.bfloat16``). When
    #: ``None``, the model class's own default is used (typically
    #: float32). Also used to cast ``pixel_values`` in
    #: :py:meth:`generate`.
    DTYPE: Optional[Any] = None
    #: Tokenizer padding side. Set to ``'left'`` for decoder-only
    #: batched generation; leave ``None`` otherwise.
    PADDING_SIDE: Optional[str] = None
    #: Extra kwargs forwarded to ``MODEL_CLS.from_pretrained()``.
    MODEL_KWARGS: Optional[dict] = None
    #: Extra kwargs forwarded to ``PROCESSOR_CLS.from_pretrained()``.
    PROCESSOR_KWARGS: Optional[dict] = None

    @staticmethod
    def inject_promptable_parameters(metadata: AppMetadata) -> None:
        """
        Add the SDK-managed promptable parameters AND a ``model``
        parameter derived from ``metadata.analyzer_versions`` to the
        app metadata. Overrides
        :py:meth:`ClamsPromptableApp.inject_promptable_parameters` for
        HF apps; call this at the end of your app's ``appmetadata()``
        function in ``metadata.py`` if your app subclasses
        :py:class:`ClamsHFPromptableApp`.

        :param metadata: the :class:`AppMetadata` instance being
            built. ``metadata.analyzer_versions`` MUST already be set
            to a non-empty ``Dict[str, str]`` (model id -> commit
            hash); this helper reads it to derive the ``model``
            parameter's choices.
        :raises ValueError: if ``metadata.analyzer_versions`` is
            missing or empty.
        """
        ClamsPromptableApp.inject_promptable_parameters(metadata)
        ClamsPromptableApp._add_model_parameter(
            metadata,
            helper_name='ClamsHFPromptableApp.inject_promptable_parameters',
            id_kind='HF model id',
            description=(
                "HuggingFace model identifier to use for this "
                "request. Must be one of the model ids declared in "
                "this app's ``analyzer_versions``; the SDK pins the "
                "corresponding commit hash at load time. When the "
                "app ships a single model (the typical case), this "
                "parameter defaults to that one model and can be "
                "omitted. Pass the full HF model id (e.g. "
                "``org/repo-name``); URL-encoding the ``/`` is "
                "optional."
            ),
        )

    def __init__(self):
        super().__init__()
        cls_name = type(self).__name__
        if self.MODEL_CLS is None:
            raise ValueError(
                f"{cls_name} must set the ``MODEL_CLS`` class attribute "
                f"(a ``transformers`` model class).")
        analyzer_versions = self._check_model_family(
            helper_name='ClamsHFPromptableApp.inject_promptable_parameters',
            id_kind='HuggingFace model ids')
        #: Per-(model_id, revision) cache of loaded
        #: ``(processor, model, device)`` triples. Populated by
        #: :py:meth:`load_model`; survives for the lifetime of this
        #: app instance.
        self._model_cache: Dict[Tuple[str, str], Tuple[Any, Any, str]] = {}
        #: References to the currently-active loaded model. Set by
        #: :py:meth:`load_model`; ``generate()`` and friends read
        #: from here. ``None`` until the first ``load_model`` call
        #: (or until ``__init__`` eager-loads a singleton family).
        self.processor: Any = None
        self.model: Any = None
        self.device: Optional[str] = None
        # Singleton families pre-load in ``__init__`` so single-model
        # apps preserve warm-start UX (no first-request latency cost).
        # Multi-member families defer to lazy loading on the first
        # ``load_model`` call.
        if len(analyzer_versions) == 1:
            only_model_id = next(iter(analyzer_versions.keys()))
            self.load_model(only_model_id)

    def load_model(
            self, model_id_or_with_rev: str,
    ) -> Tuple[Any, Any, str]:
        """
        Load (or return cached) ``(processor, model, device)`` for
        the given model id. Accepts both refined (``org/name@rev``)
        and raw (``org/name``) forms; for raw form, the revision is
        looked up from ``self.metadata.analyzer_versions``. Caches
        results per ``(model_id, revision)`` and updates
        :py:attr:`self.processor`, :py:attr:`self.model`,
        :py:attr:`self.device` to the loaded triple so subsequent
        :py:meth:`generate` calls operate on it.

        :param model_id_or_with_rev: HF model id, optionally with
            ``@<revision>`` suffix.
        :return: ``(processor, model, device)`` tuple for the loaded
            model. Same references are also stored on ``self``.
        :raises KeyError: if a raw model id is passed and is not in
            ``analyzer_versions``.
        """
        model_id, revision = self._split_model_ref(model_id_or_with_rev)
        cache_key = (model_id, revision)
        cached = self._model_cache.get(cache_key)
        if cached is not None:
            self.processor, self.model, self.device = cached
            return cached
        # Lazy import: avoids pulling torch/transformers into the base
        # clams-python install. Apps using this class must have the
        # ``[hf]`` extra installed.
        from clams.backends.hf import load_hf_model
        self.logger.info(f"Loading HF model from {model_id} @ {revision}")
        triple = load_hf_model(
            model_id,
            self.MODEL_CLS,
            processor_cls=self.PROCESSOR_CLS,
            dtype=self.DTYPE,
            padding_side=self.PADDING_SIDE,
            revision=revision,
            model_kwargs=self.model_load_kwargs(model_id, revision),
            processor_kwargs=self.PROCESSOR_KWARGS,
        )
        self.logger.info(f"HF model loaded on {triple[2]}")
        self._model_cache[cache_key] = triple
        self.processor, self.model, self.device = triple
        return triple

    def model_load_kwargs(self, model_id: str, revision: str) -> dict:
        """
        The ``model_kwargs`` forwarded to
        :func:`~clams.backends.hf.load_hf_model` (and on to
        ``from_pretrained``) for a SPECIFIC family member. The base
        implementation returns a copy of the class-level
        :py:attr:`MODEL_KWARGS`, applied uniformly to every variant.

        Override when a family mixes per-variant load requirements that
        a single class-level ``MODEL_KWARGS`` cannot express -- e.g. a
        ``analyzer_versions`` family whose members span full-precision,
        FP8, and GPTQ-Int4 builds, where only the quantized members need
        a ``quantization_config``::

            def model_load_kwargs(self, model_id, revision):
                kw = super().model_load_kwargs(model_id, revision)
                if model_id.endswith('-GPTQ-Int4'):
                    kw['quantization_config'] = ...   # gptq config
                return kw

        :param model_id: resolved HF model id (no ``@revision`` suffix).
        :param revision: resolved commit/revision being loaded.
        :return: ``model_kwargs`` dict for this variant.
        """
        return dict(self.MODEL_KWARGS or {})

    def generate(
            self,
            prompt: List[str],
            system_prompt: str = '',
            images: Optional[List[List[Any]]] = None,
            audios: Optional[List[List[Any]]] = None,
            prompt_mode: str = 'turn-taking',
            **generation_params,
    ) -> List[str]:
        """
        Default implementation of the
        :py:meth:`ClamsPromptableApp.generate` contract for
        HuggingFace ``transformers`` models. Runs N prompts in one
        forward pass; returns N decoded strings.

        Each inner list of ``images`` / ``audios`` is the bundled
        content for one prompt. When both ``images`` and ``audios``
        are given they must have the same outer length (multimodal
        pairs are stitched by index). When both are ``None``, runs as
        a single text-only prompt.

        The default body is the canonical HF chat-model pipeline:
        :py:meth:`build_conversation` -> ``apply_chat_template`` ->
        ``model.generate`` -> ``batch_decode``. Subclasses can
        customize finer-grained pieces via
        :py:meth:`build_conversation` (model-specific message shape)
        and :py:meth:`build_gen_kwargs` (model-specific generation
        kwargs) without touching this method.
        """
        if images is not None and audios is not None:
            if len(images) != len(audios):
                raise ValueError(
                    f"images and audios must have the same outer length "
                    f"when both are given; got "
                    f"{len(images)} vs {len(audios)}.")
        if images is not None:
            n = len(images)
        elif audios is not None:
            n = len(audios)
        else:
            n = 1  # text-only single prompt
        if n == 0:
            return []
        gen_kwargs = self.build_gen_kwargs(**generation_params)
        template_kwargs = self.build_template_kwargs(**generation_params)
        try:
            conversations = [
                self.build_conversation(
                    prompt, system_prompt=system_prompt,
                    images=images[i] if images is not None else None,
                    audios=audios[i] if audios is not None else None,
                    prompt_mode=prompt_mode)
                for i in range(n)
            ]
            inputs = self.processor.apply_chat_template(
                conversations,
                add_generation_prompt=True,
                tokenize=True,
                return_dict=True,
                padding=True,
                return_tensors="pt",
                **template_kwargs,
            )
            inputs = inputs.to(self.device)
            if (self.DTYPE is not None
                    and 'pixel_values' in inputs
                    and inputs['pixel_values'] is not None):
                inputs['pixel_values'] = inputs['pixel_values'].to(
                    dtype=self.DTYPE)
            generated_ids = self.model.generate(**inputs, **gen_kwargs)
            input_len = inputs.input_ids.shape[1]
            new_tokens = generated_ids[:, input_len:]
            return self.processor.batch_decode(
                new_tokens, skip_special_tokens=True)
        except Exception as e:
            self.logger.error(
                f"Error processing batch: {e}", exc_info=True)
            return [''] * n

    @staticmethod
    def build_gen_kwargs(
            max_new_tokens: int = 512,
            temperature: float = 0.0,
            top_p: float = 1.0,
            top_k: int = 50,
            **_unused,
    ) -> dict:
        """
        Translate the SDK's promptable-parameter values into
        HuggingFace ``model.generate()`` kwargs. Greedy decoding
        (``do_sample=False``) when ``temperature == 0.0``; sampled
        decoding with the given ``top_p`` / ``top_k`` otherwise.

        Subclasses MAY override to add model-specific generation
        kwargs (``num_beams``, ``repetition_penalty``, custom
        stopping criteria, ``do_sample`` overrides, etc.). The base
        implementation accepts any extra keyword args and silently
        ignores them, so subclasses can pass through the full
        ``**parameters`` dict from ``_annotate`` without filtering.
        """
        gen_kwargs: Dict[str, Any] = {'max_new_tokens': max_new_tokens}
        if temperature > 0:
            gen_kwargs.update({
                'do_sample': True,
                'temperature': temperature,
                'top_p': top_p,
                'top_k': top_k,
            })
        return gen_kwargs

    def build_template_kwargs(self, **generation_params) -> dict:
        """
        Extra keyword arguments to pass to
        ``processor.apply_chat_template`` in :py:meth:`generate`, beyond
        the SDK-fixed ones (``add_generation_prompt``, ``tokenize``,
        ``return_dict``, ``padding``, ``return_tensors``). The base
        implementation returns ``{}``.

        Override to inject model-specific chat-template controls without
        having to reimplement :py:meth:`generate`. This is where an app
        honors the SDK ``useReasoning`` parameter, mapping it onto the
        backend's reasoning switch. Common cases:

        * ``{'enable_thinking': bool(generation_params.get('use_reasoning'))}``
          to bind ``useReasoning`` to a reasoning ("thinking") model's
          template switch;
        * ``{'tools': [...]}`` or ``{'documents': [...]}`` for tool-use /
          RAG chat templates.

        Keys MUST NOT collide with the SDK-fixed kwargs above. Unknown
        keys are passed through to the template's render context, where
        a template that does not reference them simply ignores them.
        """
        return {}


class ClamsGGUFPromptableApp(ClamsPromptableApp):
    """
    Base class for promptable CLAMS apps that run a GGUF model with
    llama.cpp (experimental). The model runs in a private inference
    server that the app owns: the app picks the pinned model, starts
    the server on localhost, talks to it through the OpenAI-compatible
    chat API, and stops it on exit. It never connects to a server it
    did not start.

    The default launcher (:py:meth:`launch_server`) runs llama.cpp's
    ``llama-server`` on a GGUF model from the Hugging Face Hub, via
    :mod:`clams.backends.llamaserver`. A subclass can override
    :py:meth:`launch_server` to start another OpenAI-compatible server;
    :py:meth:`generate` only needs the returned object's ``chat()``.

    Models are declared like :class:`ClamsHFPromptableApp` families:
    ``analyzer_versions`` maps each model id to a pinned commit hash,
    and the SDK derives the ``model`` runtime parameter from it. For
    the llama-server launcher, a model id is ``<hub repo>`` or
    ``<hub repo>:<quantization>``; the variant picks the GGUF file
    (and the repo's ``mmproj`` file, for image and audio input) by
    name.
    :py:attr:`MODEL_FILES` names the files explicitly when that is
    ambiguous. Example::

        class MyGGUFCaptioner(ClamsGGUFPromptableApp):
            # In metadata.py:
            #     analyzer_versions={
            #         "ggml-org/gemma-3-4b-it-GGUF:Q8_0": "<commit>",
            #     }
            # plus a call to
            # ClamsGGUFPromptableApp.inject_promptable_parameters(
            #     metadata).

            def _annotate(self, mmif, **parameters):
                self.load_model(parameters['model'])
                # ... self.generate_batched(prompt, images=..., ...)
                # ... self.response_to_grounded_textdocument(...)
                ...

    Requires the ``[llamaserver]`` extra and a ``llama-server``
    executable (see :func:`clams.backends.llamaserver.find_llama_server`).
    """

    #: Explicit file names per model id, for repositories where the
    #: quantization tag does not pick exactly one file, e.g.
    #: ``{'org/repo-GGUF:Q8_0': {'model': 'm-Q8_0.gguf',
    #: 'mmproj': 'mmproj-m-f16.gguf'}}``. ``'model'`` may also be a
    #: list of shard files. Models not listed here are resolved from
    #: the repository file listing.
    MODEL_FILES: dict[str, dict[str, Any]] | None = None
    #: Default values of llama.cpp's ``LLAMA_ARG_*`` environment
    #: variables, for the server settings the app's models need (see
    #: the llama.cpp documentation for the variables and their
    #: defaults, which change between llama.cpp releases). A variable
    #: set in the environment of the app process takes precedence, and
    #: settings not given here or there are left to llama-server's
    #: defaults; see :mod:`clams.backends.llamaserver`. The settings in
    #: effect are logged when the server starts, and the context size
    #: and slot count are kept in ``self.server.slot_context`` and
    #: ``self.server.slots``. A prompt (system and user text, images,
    #: and the generated tokens) that does not fit in a slot fails the
    #: request with an error naming the size. For the recommended slot
    #: count, see :ref:`gguf-promptable`.
    LLAMA_ARGS: dict[str, str] = {}

    # ``RESTIFIER_*``: the HTTP wrapper constraints any app may declare
    # (see :class:`ClamsApp`); the model lives in a process this app
    # owns, so the serving process must not be forked or restarted
    # around it.
    #
    #: One worker. A singleton family starts its server when the app is
    #: created, before gunicorn forks, so all workers would share that
    #: one server; a multi-member family starts the server on first use
    #: inside a worker, so each worker would hold its own copy of the
    #: model. Raise this only if the GPUs can hold one model per worker.
    RESTIFIER_PRODUCTION_WORKERS: int = 1
    #: Never replace a worker: a replacement would stop and restart the
    #: server, and reload the model, on every request.
    RESTIFIER_PRODUCTION_MAX_REQUESTS: int = 0

    #: The promptable parameters of
    #: :py:attr:`ClamsPromptableApp.promptable_parameters` except
    #: ``parallelPrompts``: llama-server decodes at most as many requests
    #: together as it has slots, so :py:meth:`generate_batched` always
    #: sends that many at a time.
    promptable_parameters = [
        p for p in ClamsPromptableApp.promptable_parameters
        if p['name'] != 'parallelPrompts']

    @staticmethod
    def inject_promptable_parameters(metadata: AppMetadata) -> None:
        """
        Add the SDK-managed promptable parameters (see
        :py:attr:`promptable_parameters`) AND a ``model`` parameter
        derived from ``metadata.analyzer_versions``. Call this at the end
        of ``appmetadata()`` in ``metadata.py`` if your app subclasses
        :py:class:`ClamsGGUFPromptableApp`.

        :raises ValueError: if ``metadata.analyzer_versions`` is
            missing or empty.
        """
        for param in ClamsGGUFPromptableApp.promptable_parameters:
            metadata.add_parameter(**param)
        ClamsPromptableApp._add_model_parameter(
            metadata,
            helper_name=(
                'ClamsGGUFPromptableApp.inject_promptable_parameters'),
            id_kind='model id',
            description=(
                "Model to use for this request. Must be one of the "
                "model ids declared in this app's "
                "``analyzer_versions``; the SDK pins the corresponding "
                "commit hash at load time. A model id is a Hugging "
                "Face repository, optionally followed by "
                "``:<quantization>`` (e.g. ``org/repo-GGUF:Q8_0``). "
                "When the app ships a single model, this parameter "
                "defaults to it and can be omitted."
            ),
        )

    def __init__(self):
        super().__init__()
        analyzer_versions = self._check_model_family(
            helper_name=(
                'ClamsGGUFPromptableApp.inject_promptable_parameters'),
            id_kind='model ids')
        #: The running server (``None`` until :py:meth:`load_model`).
        self.server: Any = None
        #: ``(model_id, revision)`` the running server serves.
        self.loaded_model: Optional[Tuple[str, str]] = None
        self._load_lock = threading.Lock()
        # singleton families start their server at init, like the HF
        # backend pre-loads; multi-member families start on first use
        if len(analyzer_versions) == 1:
            self.load_model(next(iter(analyzer_versions.keys())))

    def load_model(self, model_id_or_with_rev: str) -> Any:
        """
        Make sure the server for the given model is running, stopping
        the server of a previously loaded model first, so one model
        holds GPU memory at a time. Accepts both refined
        (``<model id>@<rev>``) and raw (``<model id>``) forms.

        A server started by another process (the gunicorn master, for a
        singleton family that starts its server before the fork) is
        used as it is: this process cannot stop or replace it.

        :return: the server object (also stored on ``self.server``).
        :raises RuntimeError: if a server owned by another process
            serves a different model, or has stopped.
        """
        model_id, revision = self._split_model_ref(model_id_or_with_rev)
        with self._load_lock:
            if (self.loaded_model == (model_id, revision)
                    and self.server is not None
                    and self.server.is_running()):
                return self.server
            owned = getattr(self.server, 'owned_here', lambda: True)()
            if self.server is not None and not owned:
                state = ('is not running'
                         if self.loaded_model == (model_id, revision)
                         else 'serves a different model')
                raise RuntimeError(
                    f"The model server was started by another process "
                    f"for {self.loaded_model} and {state}; this process "
                    f"cannot replace it. Restart the app.")
            if self.server is not None:
                self.logger.info(
                    f"Stopping server for {self.loaded_model}")
                self.server.stop()
                self.server = None
                self.loaded_model = None
            self.logger.info(
                f"Starting server for {model_id} @ {revision}")
            self.server = self.launch_server(model_id, revision)
            self.loaded_model = (model_id, revision)
            return self.server

    def _model_files(self, model_id: str,
                     revision: str) -> Tuple[List[str], Optional[str]]:
        """
        File names of the given model in its repository:
        ``(model_files, mmproj_file)``. Uses :py:attr:`MODEL_FILES`
        when it lists the model, the repository file listing otherwise.
        """
        explicit = (self.MODEL_FILES or {}).get(model_id)
        if explicit is not None:
            files = explicit['model']
            files = [files] if isinstance(files, str) else list(files)
            return files, explicit.get('mmproj')
        from clams.backends.llamaserver import resolve_gguf_files
        repo_id, _, variant = model_id.partition(':')
        return resolve_gguf_files(repo_id, revision, variant)

    def launch_server(self, model_id: str, revision: str) -> Any:
        """
        Download the pinned GGUF files and start ``llama-server`` on
        localhost, with :py:attr:`LLAMA_ARGS` as default settings.

        Override to launch a different OpenAI-compatible server, or to
        pass other :class:`~clams.backends.llamaserver.LlamaServer`
        arguments (e.g. longer timeouts); the returned object needs
        ``chat(messages, **params) -> str``, ``is_running() -> bool``
        and ``stop()``.

        :raises RuntimeError: if the server fails to start.
        """
        from clams.backends import llamaserver
        repo_id = model_id.partition(':')[0]
        model_names, mmproj_name = self._model_files(model_id, revision)
        model_paths, mmproj_path = llamaserver.download_gguf(
            repo_id, revision, model_names, mmproj_name)
        # TODO: record the server's slot count, context per slot and
        #   llama.cpp build (``/props``) in the view's ``appProfiling``;
        #   the slot count can change outputs. ``hwFetch`` reports no GPU
        #   memory for this backend: ``_profile_cuda_memory`` needs torch
        #   and cannot see the server process.
        return llamaserver.LlamaServer(
            model_paths[0], mmproj_path, llama_args=self.LLAMA_ARGS,
            logger=self.logger).start()

    def generate_batched(
            self,
            prompt: List[str],
            system_prompt: str = '',
            images: Optional[List[List[Any]]] = None,
            audios: Optional[List[List[Any]]] = None,
            prompt_mode: str = 'turn-taking',
            parallel_prompts: Optional[int] = None,
            **generation_params,
    ) -> List[str]:
        """
        Run N prompts as :py:meth:`generate` does, keeping every server
        slot busy (a prompt starts as soon as a slot is free), and
        report progress through :py:meth:`report_progress` as each
        prompt finishes. Returns N outputs in input order. The other
        arguments are as in :py:meth:`ClamsPromptableApp.generate_batched`.

        :param parallel_prompts: not accepted; the server's slot count
            sets how many prompts run together.
        :raises ValueError: if ``parallel_prompts`` is given, or as in
            :py:meth:`generate`.
        """
        if parallel_prompts is not None:
            raise ValueError(
                f"{type(self).__name__} takes no parallel_prompts: "
                f"llama-server decodes as many prompts together as it has "
                f"slots, a server setting.")
        return self._run_prompts(
            prompt, system_prompt, images, audios, prompt_mode,
            generation_params, report=True)

    def generate(
            self,
            prompt: List[str],
            system_prompt: str = '',
            images: Optional[List[List[Any]]] = None,
            audios: Optional[List[List[Any]]] = None,
            prompt_mode: str = 'turn-taking',
            **generation_params,
    ) -> List[str]:
        """
        Run N independent prompts against the server, as many at a time
        as the server has slots, and return N outputs in order. Images
        go to the server as base64 data URLs. An audio input is
        WAV-encoded audio as ``bytes``, held in memory, and goes to the
        server in base64; the app decodes the source media, resamples
        and cuts the audio to what its model takes, and encodes the
        samples as WAV.
        Whether a model takes images or audio depends on the model and
        its ``mmproj`` file; the server rejects a prompt with media the
        model cannot read. A prompt that fails is
        logged and yields ``''``, as in the HF backend, except a prompt
        longer than the context of a server slot (see
        :py:attr:`LLAMA_ARGS`): that is a configuration problem, so it
        fails the request.

        Generation parameters are mapped by :py:meth:`build_request_params`;
        :py:meth:`build_template_kwargs` adds ``chat_template_kwargs``
        (e.g. a reasoning switch). In ``user-only`` multi-turn mode,
        each user turn is sent in sequence with the earlier replies
        filled in, and the last reply is returned.

        :raises RuntimeError: if no model is loaded.
        :raises ValueError: if ``images`` and ``audios`` are both given
            with different outer lengths, or for a prompt that does not
            fit in the context of a server slot; the prompts not yet
            sent are then dropped.
        """
        return self._run_prompts(
            prompt, system_prompt, images, audios, prompt_mode,
            generation_params, report=False)

    def _run_prompts(self, prompt: List[str], system_prompt: str,
                     images: Optional[List[List[Any]]],
                     audios: Optional[List[List[Any]]], prompt_mode: str,
                     generation_params: Dict[str, Any],
                     report: bool) -> List[str]:
        """
        Send the prompts of :py:meth:`generate` to the server, as many
        at a time as it has slots, and return the outputs in input
        order; with ``report``, call :py:meth:`report_progress` before
        the first and after each finished prompt.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from clams.backends.llamaserver import ContextSizeError
        if images is not None and audios is not None \
                and len(images) != len(audios):
            raise ValueError(
                f"images and audios must have the same outer length "
                f"when both are given; got "
                f"{len(images)} vs {len(audios)}.")
        if self.server is None:
            raise RuntimeError(
                "No model is loaded; call ``load_model`` first.")
        groups = images if images is not None else audios
        n = len(groups) if groups is not None else 1
        if n == 0:
            return []
        params = self.build_request_params(**generation_params)
        template_kwargs = self.build_template_kwargs(**generation_params)
        if template_kwargs:
            params['chat_template_kwargs'] = template_kwargs

        def run_one(i: int) -> str:
            conversation = self.build_conversation(
                prompt, system_prompt=system_prompt,
                images=images[i] if images is not None else None,
                audios=audios[i] if audios is not None else None,
                prompt_mode=prompt_mode)
            try:
                return self._chat(conversation, params)
            except ContextSizeError as e:
                n_images = len(images[i]) if images is not None else 0
                n_audios = len(audios[i]) if audios is not None else 0
                slot = getattr(self.server, 'slot_context', None)
                raise ValueError(
                    f"A prompt with {n_images} images and {n_audios} "
                    f"audio clips does not fit in "
                    f"the context of a server slot "
                    f"({slot or 'unknown'} tokens). Lower "
                    f"maxImagesPerPrompt, or give the server a larger "
                    f"context (see the llama.cpp documentation). Server "
                    f"message: {e}") from e
            except Exception as e:
                self.logger.error(
                    f"Error processing prompt {i}: {e}", exc_info=True)
                return ''

        if report:
            self.report_progress(0, n)
        outputs = [''] * n
        slots = getattr(self.server, 'slots', 1)
        with ThreadPoolExecutor(max_workers=max(1, min(n, slots))) as pool:
            futures = {pool.submit(run_one, i): i for i in range(n)}
            try:
                for done, future in enumerate(as_completed(futures), 1):
                    outputs[futures[future]] = future.result()
                    if report:
                        self.report_progress(done, n)
            except BaseException:
                # leave the prompts not yet sent unsent
                for future in futures:
                    future.cancel()
                raise
        return outputs

    def _chat(self, conversation: Union[List[dict], List[List[dict]]],
              params: dict) -> str:
        from clams.backends.llamaserver import to_openai_messages
        if conversation and isinstance(conversation[0], list):
            # user-only multi-turn: progressively extending prefixes
            # with ``content=None`` assistant placeholders
            replies: List[str] = []
            for prefix in cast(List[List[dict]], conversation):
                filled, used = [], 0
                for message in prefix:
                    if (message['role'] == 'assistant'
                            and message['content'] is None):
                        message = {**message, 'content': replies[used]}
                        used += 1
                    filled.append(message)
                replies.append(self.server.chat(
                    to_openai_messages(filled), **params))
            return replies[-1]
        return self.server.chat(
            to_openai_messages(cast(List[dict], conversation)), **params)

    @staticmethod
    def build_request_params(
            max_new_tokens: int = 512,
            temperature: float = 0.0,
            top_p: float = 1.0,
            top_k: int = 50,
            **_unused,
    ) -> dict:
        """
        Translate the SDK's promptable-parameter values into
        chat-completion request fields. ``temperature == 0.0`` gives
        greedy decoding. ``top_k`` is not part of the OpenAI API, but
        llama-server (and vLLM) accept it.

        ``cache_prompt`` is off: llama-server's prompt cache reuses the
        computed prefix of an earlier request, which changes outputs
        even with greedy decoding, so the same input would not always
        give the same output. Turn it on in an override when speed on
        repeated prefixes matters more than reproducibility.

        Subclasses MAY override to add server-specific fields
        (``repeat_penalty``, ``seed``, ``response_format``, ...). Extra
        keyword args are ignored, so ``_annotate`` can pass the full
        generation parameter dict.
        """
        return {'max_tokens': max_new_tokens, 'temperature': temperature,
                'top_p': top_p, 'top_k': top_k, 'cache_prompt': False}

    def build_template_kwargs(self, **generation_params) -> dict:
        """
        Extra variables for the server-side chat template, sent as the
        request's ``chat_template_kwargs``. The base implementation maps
        the SDK ``useReasoning`` parameter onto ``enable_thinking``, the
        switch of Gemma 4, Qwen3 and similar templates, so reasoning is
        off unless requested; templates that do not use the variable
        ignore it. Override for other template variables.
        """
        return {'enable_thinking':
                bool(generation_params.get('use_reasoning', False))}


class ParameterCaster(object):

    def __init__(self, param_spec: Mapping[str, Tuple[str, bool]]):
        """
        A helper class to convert parameters passed by HTTP query strings to
        proper python data types.

        :param param_spec: A specification of a data types of parameters
        """
        self.param_spec = {pname: (python_type[ptype_str], pmultivalued) 
                           for pname, (ptype_str, pmultivalued) in param_spec.items()}

    def cast(self, args: Dict[str, List[str]]) \
            -> Dict[str, Union[real_valued_primitives, List[real_valued_primitives], Dict[str, str]]]:
        """
        Given parameter specification, tries to cast values of args to specified Python data types.
        Note that this caster deals with query strings, thus all keys and values in the input args are plain strings. 
        Also note that the caster does not handle "unexpected" parameters came as an input. 
        Handling (raising an exception or issuing a warning upon receiving) an unexpected runtime parameter 
        must be done within the app itself.
        Thus, when a key is not found in the parameter specifications, it should just pass it as a vanilla string.

        :param args: k-v pairs
        :return: A new dictionary of type-casted args, of which keys are always strings (parameter name), 
                 and values are either 
                 1) a single value of a specified type (multivalued=False)
                 2) a list of values of a specified type (multivalued=True) (all duplicates in the input are kept)
                 3) a nested string-string dictionary (type=map ⊨ multivalued=True)
                 With the third case, developers can further process the nested values into a more complex data types or
                 structures, but that is not in the scope of this Caster class. 
        """
        casted: Dict[str, Any] = {}
        for k, vs in args.items():
            assert isinstance(vs, list), f"Expected a list of values for key {k}, but got {vs} of type {type(vs)}"
            assert all(isinstance(v, str) for v in vs), f"Expected a list of strings for key {k}, but got {vs} of types {[type(v) for v in vs]}"
            if k in self.param_spec:
                valuetype, multivalued = self.param_spec[k]
                for v in vs:
                    if multivalued or k not in casted:  # effectively only keeps the first value for non-multi params
                        value: Any = v
                        if valuetype == bool:
                            value = self.bool_param(v)
                        elif valuetype == float:
                            value = self.float_param(v)
                        elif valuetype == int:
                            value = self.int_param(v)
                        elif valuetype == str:
                            value = self.str_param(v)
                        elif valuetype == dict:
                            value = self.kv_param(v)
                        if multivalued:
                            if valuetype == dict:
                                casted.setdefault(k, {}).update(value)
                            else:
                                casted.setdefault(k, []).append(value)
                        else: 
                            casted[k] = value
                # when an empty value is passed (usually as a default value)
                # just add an empty list or dict as a placeholder
                # explicit check for `len == 0` is required to prevent 
                # empty values are set for params that don't have default values
                if multivalued and len(vs) == 0:
                    if valuetype == dict:
                        casted.setdefault(k, {})
                    else:
                        casted.setdefault(k, [])
            else:
                # if the parameter is not defined in the spec, there's no easy way to figure out 
                # the user's intention whether it should be a list (multivalued) or a single value.
                if len(vs) == 1:
                    casted[k] = vs[0]
                else:
                    casted[k] = vs
        return casted

    @staticmethod
    def bool_param(value) -> bool:
        """
        Helper function to convert string values to bool type.
        """
        return False if value in falsy_values else True

    @staticmethod
    def float_param(value) -> float:
        """
        Helper function to convert string values to float type.
        """
        return float(value)

    @staticmethod
    def int_param(value) -> int:
        """
        Helper function to convert string values to int type.
        """
        return int(value)

    @staticmethod
    def str_param(value) -> str:
        """
        Helper function to convert string values to string type.
        """
        return value
    
    @staticmethod
    def kv_param(value) -> Dict[str, str]:
        """
        Helper function to convert a colon-separated string into a
        single-entry dictionary. The first colon is used as the
        key-value delimiter; colons are not allowed in keys.

        :param value: a colon-separated key-value string (e.g. ``key:value``)
        :type value: str
        :returns: a single-entry dict parsed from the input
        :rtype: Dict[str, str]
        """
        k, v = value.split(map_param_kv_delimiter, 1)
        if map_param_kv_delimiter in v:
            warnings.warn(
                f"The map parameter value {value!r} contains "
                f"multiple '{map_param_kv_delimiter}' characters. "
                f"Only the first one is used as the delimiter "
                f"(key={k!r}, value={v!r}). "
                f"Colons are not allowed in map parameter keys."
            )
        return {k: v}
