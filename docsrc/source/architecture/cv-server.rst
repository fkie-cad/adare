*********
CV Server
*********

The CV server (``adare-cv-server``) is a standalone process that provides
computer vision capabilities for ADARE experiments. It runs on the **host
machine**, not inside the VM, keeping heavy OpenCV and OCR
dependencies out of the guest.

.. contents:: On this page
   :local:
   :depth: 2


Architecture
============

The server is built on `FastMCP <https://github.com/jlowin/fastmcp>`_ and
exposes its tools via the Model Context Protocol (MCP) over a streamable
HTTP transport. By default it listens on ``localhost:13109/mcp``.

The host-side ``MCPServerManager``
(``adare.backend.experiment.mcp_server_manager``) starts the CV server as a
subprocess before experiment execution. If a server is already running on
the configured port, the manager attaches to it rather than starting a
duplicate.

Four MCP tools are registered:

- ``find_icon`` -- locate an icon image within a screenshot.
- ``find_text`` -- find a text string within a screenshot.
- ``get_all_text`` -- extract all visible text from a screenshot.
- ``get_engine_info`` -- describe the OCR profile (engine, models + sha256,
  parameters); recorded per run as ``ocr.yml``.


Detection Methods
=================

Icon detection (``find_icon``) compares every place it suggests at full resolution
before it counts as found (``adare_cv_server.verified_search``):

1. The icon decides what is compared: the whole picture, only its opaque pixels
   if it has transparent ones, or only its shape if it has a single color. Such
   symbols are found in any color of the theme.
2. The original size is searched first. If it is not an exact match, sizes 6%
   apart are compared on a reduced screenshot (0.4-3x for a crop, 0.05-4x for an
   icon file). This only suggests places.
3. Each suggested place is compared in color at full resolution, with its size
   tuned to the pixel. From a similarity of 0.9 the icon counts as found.
4. A changed border, such as a focus frame, is forgiven. A different detail, such
   as another badge on the same icon, is not.

If nothing is found, the result names the most similar place (``near_miss``), and
the error of the step and ``adare runs report`` say so. If that place is the icon,
it looks different in this version of the software: take a new crop. It is not
clicked, because at this similarity right and wrong places cannot be told apart.

The number of CPU cores and threads changes the time of a search, not its result.

``adare-cv-server/scripts/icon_search_compare.py`` runs both searches on the
screenshots of recorded runs and draws every click that would change.

Former search (stages)
----------------------

``ADARE_ICON_SEARCH=stages``, set where the CV server runs, brings back the search
that was the default up to adare 0.1.2. It finds more, but also clicks wrong places:
on 80 recorded searches it was right 33 times and wrong 40 times, the current search
42 times and never. Use it to repeat an old run as it was.

It runs several independent stages at the same time and merges their matches. A stage that fails does not affect the others.

.. list-table:: Stages
   :header-rows: 1
   :widths: 28 10 62

   * - Stage
     - Weight
     - Purpose
   * - Canny edges, scales 0.1-10x
     - 1.0
     - Compares outlines, so it tolerates other colors and light or dark themes.
   * - Grayscale template, scales 0.1-10x
     - 0.95
     - Pixel-exact matches at other sizes. Transparent pixels are masked.
   * - SIFT
     - 0.90
     - Keypoint matching for complex or gradient icons.
   * - ORB
     - 0.85
     - Keypoint matching, only for textured icons (decided by Laplacian variance):
       on flat icons it would match text edges.
   * - Template at 1.0x
     - 0.80
     - Catch-all with a relaxed threshold.

Each similarity is multiplied by the weight of its stage. A global non-maximum
suppression (IoU 0.5) then removes duplicates. The result lists locations,
similarities, box sizes and the methods that found each location.

The matchers are in ``adare_cv_server.feature_matching``, the stages and the
merging in ``adare_cv_server.server``.

Benchmark
---------

``make bench`` measures where ADARE clicks, and how long a search takes, with both
searches on drawn screens whose correct answers are known:

- **search**: icons in several sizes and on several backgrounds, symbols,
  lookalikes that differ in a badge, and icons that are not on the screen.
- **replay**: a click on every widget of a drawn desktop is recorded and replayed
  with the real recorder, playbook parser and target resolver: on the same screen,
  with another clock and the window moved, and with a list scrolled.

.. code-block:: bash

   make bench BENCH_ARGS="--out before.json"
   make bench BENCH_ARGS="--baseline before.json"        # fails if a count got worse
   make bench BENCH_ARGS="--screenshots PROJECT/run"     # also on your own screenshots
   make bench BENCH_ARGS="--jobs 1 --cores 1"            # time of a single search on one core

Counts are comparable between computers, times are not, so only counts can fail.

Equal Icons
-----------

If the best match is on the screen several times, ``equal_to_best`` lists all places that show the same
picture. The scores cannot tell this: rounding makes them differ, and so do the weights of the methods. So
the places are compared pixel by pixel, without the transparent parts of the icon and with up to 2 pixels of
shift. They are equal if no 3x3 pixels differ by more than 8 of 255 gray levels on average, which is less
than can be seen. An icon with another badge or a dimmed one is a different picture.

What a Run Records
------------------

Each click on an image or text keeps how its target was found, in the action's
result and in the forensic log (``match``): ``similarity``, ``found_by`` (the search
method), the ``size`` on the screen, the number of ``candidates``, the similarity of
the ``runner_up`` and the ``image_sha256`` of the image that was searched. If the image was on the screen
several times and the playbook has no strategy, ``equal_copies`` has the number, and the summary of the run
names the image.


Text Detection
==============

OCR decides where ADARE clicks, so the OCR engine is part of an experiment's
reproducibility: engine, model files and parameters form a pinned **profile**,
and every run records the profile that served it.

.. list-table:: OCR profiles
   :header-rows: 1
   :widths: 22 78

   * - Profile
     - Engine
   * - ``rapidocr-v5m-latin`` (default)
     - RapidOCR on onnxruntime (CPU on Linux, Windows and macOS): PP-OCRv5
       mobile detection + mobile *Latin* recognition (umlauts and accents),
       with leading-glyph tolerance. ``rapidocr-v5m-en`` uses the English
       recognizer instead (``--ocr-lang en``).
   * - ``paddle-legacy``
     - The previous PaddleOCR path (PP-OCRv5 server detection + English mobile
       recognition), byte-for-byte unchanged. Needs the ``paddle`` extra of
       ``adare-cv-server``; kept until existing experiments are A/B-validated.

Measured on 60 real 1080p screenshots (M4 Max, CPU): RapidOCR takes
0.2-0.3 s per frame with ~1 GB peak memory, PaddleOCR 11.3 s and 6-21 GB;
word recall 97.4% vs 95.1%; exact lines on rendered German UI text 92% vs 76%.

**Selection.** The engine is chosen once per server process:
``adare-cv-server --ocr-engine {rapidocr,paddle} --ocr-lang {latin,en}``
(environment fallbacks ``ADARE_OCR_ENGINE`` / ``ADARE_OCR_LANG``). The client
always passes both explicitly: the global default comes from
``ADARE_OCR_ENGINE`` / ``ADARE_OCR_LANG`` (or ``~/.adare/config.json``), and an
experiment can pin its own in ``metadata.yml``:

.. code-block:: yaml

   environments: [ubuntu2404]
   ocr:
     engine: paddle   # keep this experiment on the legacy profile
     # lang: latin    # rapidocr only: latin (default) or en

``ADARE_OCR_THREADS`` sets the onnxruntime threads per server (default 4); it
changes speed only, not results. ``ADARE_CV_THREADS`` does the same for the
multi-scale icon search (default 4). ``ADARE_CV_MAX_THREADS`` caps the busy
matching threads of one server (default: half the CPUs, at most 8), and
``ADARE_CV_PARALLEL_STAGES=0`` runs the stages one after another.

**Model pinning.** RapidOCR model files are pinned by sha256
(``OCRProfiles`` in ``adare_cv_server.constants``). On first use they are
downloaded to RapidOCR's model directory (or ``ADARE_OCR_MODEL_DIR``) and
verified; an existing file with another hash is a hard error, never silently
re-downloaded. OpenCV is pinned too (workspace ``constraint-dependencies``):
the ``cv2`` version alone changed RapidOCR output on 10 of 60 benchmark frames.

**Provenance.** After the server starts, the client calls the
``get_engine_info`` tool and writes ``<run>/ocr.yml`` (``ocr-<machine>.yml``
per machine of a multi-machine run): profile, engine and package versions,
model names + sha256, parameters, language, glyph tolerance and the
cv-server version. It also loads the models, so a model problem surfaces at
run start rather than at the first click.

**Per-frame cache.** ``OCRProcessor`` (``adare_cv_server.ocr_processing``)
keeps an LRU of 64 results keyed by sha256 of the screenshot bytes plus the
profile fingerprint, and identical concurrent requests share one computation.
The client OCRs the same frame repeatedly (multi-leaf ``wait_until``,
``when`` conditions, ``ClosestTo`` reference + target, failure evidence,
polling an unchanged screen); a hit returns exactly what a fresh run would.
OCR itself runs on a single-worker thread pool, off the async server loop.

**Leading-glyph tolerance** (rapidocr profiles only). A line also matches
when one leading run of one or two non-word glyphs is stripped
(``>Bookmarks Menu``, ``• Other``, ``★All``): the Latin model reads tree
arrows as ``>``. The reported text stays the line as read. It is off for
``paddle-legacy``.

**Known differences** between the profiles: about one in six anchored-line
queries can resolve differently; RapidOCR's mobile detector merges two words
up to ~30 px apart into one line (PaddleOCR splits from 30 px), which moves
the click centre of a substring query to the middle of the merged line.

The ``find_text`` tool supports four matching modes:

- **substring** (default) -- case-insensitive substring search.
- **regex** -- regular expression matching with configurable flags
  (``IGNORECASE``, ``MULTILINE``, ``DOTALL``, ``VERBOSE``).
- **fuzzy** -- tolerates OCR inaccuracies via Levenshtein distance.
  Supports ``allow_missing_chars`` (allow specific characters to be absent,
  useful for punctuation that OCR often drops), ``max_missing`` (maximum
  number of missing characters), and ``min_similarity`` (ratio threshold).
- **regex_fuzzy** -- regex match first, then fuzzy similarity check on the
  matched text.

The ``get_all_text`` tool returns every text detection with its bounding box
centre coordinates and confidence score. Output can be JSON or CSV.


Host-Side Operation
===================

All CV processing happens on the host. The workflow is:

1. The host requests a screenshot from the guest agent via the
   ``screenshot`` WebSocket tool call.
2. The guest agent captures the screen (PyAutoGUI) and returns the image
   as base64-encoded PNG.
3. The host forwards the screenshot (still base64-encoded) to the CV
   server via an MCP tool call (``find_icon``, ``find_text``, or
   ``get_all_text``).
4. The CV server decodes the image, runs the detection algorithm, and
   returns coordinates and confidence scores.
5. The host uses the coordinates for subsequent GUI actions (clicking a
   found icon or text element).

This design keeps the VM image clean -- no OpenCV, OCR engine, or large
model files are needed inside the guest, preserving forensic integrity.


Integration with Playbooks
===========================

Playbook actions reference visual targets by type:

- **Image targets** -- a PNG icon file. The host reads the file, base64
  encodes it, and sends it alongside the screenshot to ``find_icon``.
- **Text targets** -- a string or regex pattern. Sent to ``find_text``
  with the matching mode and parameters specified in the playbook YAML.

The ``CVService`` (``adare.backend.experiment.host_services.cv_service``)
provides a clean abstraction over the MCP client, used by host-side test
executors and the target resolver (``target_resolver.py``) to convert
playbook targets into screen coordinates.

Debug output can be enabled with the ``--debug-output-dir`` flag when
starting the CV server. This saves annotated screenshots (with bounding
boxes drawn on detected regions) and CSV files with all detection
results, useful for diagnosing false positives or missed detections.

Experiment and diff runs start the server with ``--exit-with-parent``: it
watches the ``adare`` process that started it and exits once that process is
gone, so a crashed or killed run does not leave a server holding its port and
its OCR models in memory. Dev sessions start it without the flag, because their
server deliberately outlives the ``adare dev`` command that started it; it is
stopped by ``adare dev stop``/``remove``.
