click
=====

Click on GUI elements using image recognition, text matching, or coordinates.

Usage Examples
--------------

**Click by Image**

.. code-block:: yaml

   actions:
     - click:
         target:
           image: "save_button.png"
           confidence: 0.8
         description: "Click the Save button"

**Click by Text**

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "OK"
           case_sensitive: false
         description: "Click OK dialog button"

**Click at Coordinates**

.. code-block:: yaml

   actions:
     - click:
         target:
           position: [150, 300]
         description: "Click at specific location"

Parameters
----------

.. list-table::
   :widths: 20 15 65
   :header-rows: 1

   * - Parameter
     - Type
     - Description
   * - ``target``
     - Target
     - Element to click - image, text, or coordinates (required)
   * - ``type``
     - string
     - Click type: ``left``, ``right``, or ``double`` (default: ``left``)
   * - ``description``
     - string
     - Human-readable description (optional)
   * - ``verify``
     - mapping
     - Effect check, one of ``exists: <target>`` / ``not_exists: <target>`` (optional)
   * - ``retries``
     - int
     - Extra click attempts when ``verify`` does not hold (default 0; requires ``verify``)
   * - ``verify_timeout``
     - float
     - Seconds to poll ``verify`` after each click (default 3.0; one check is always made)
   * - ``effect``
     - string
     - ``none``: no screen change expected, skips the automatic effect check (see :doc:`/guide/negative-results`)

Verify and Retry
----------------

A click is reported successful as soon as the input events were delivered. The automatic
effect check (:doc:`/guide/negative-results`) only records whether the screen changed near
the click; it does not show that the widget reacted as intended (a menu that only showed
its hover state). Add ``verify`` to check the effect and re-click if it is absent:

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "^Tools$"
           text_match: {mode: regex}
         verify:
           exists:
             text: "Settings"
         retries: 2
         verify_timeout: 3
         description: "Open the Tools menu (re-click if it did not open)"

After each click the condition is polled for up to ``verify_timeout`` seconds. If it does
not hold and attempts remain, the target is resolved again (fresh detection, no cached
match) and clicked again. If it never holds the action fails. A click whose target was not
found, or whose input delivery failed, is not retried. Do not use ``retries`` on a click
that navigates or toggles (a second click may undo the first): use ``retries: 0`` with
``verify`` to only check.

``ADARE_CLICK_SETTLE_MS`` (environment, default ``10``) sets the pause between the pointer
move and the button press on QEMU hosts; raise it if widgets ignore a click that arrives
right after the pointer.

Target Options
--------------

- ``image``: Path to reference image with optional ``confidence`` (0.0-1.0)
- ``text``: Text to find with optional ``text_match`` configuration
- ``cell``: ``{row, column}`` of a table or spreadsheet, see `Clicking a Cell`_
- ``position``: [x, y] pixel coordinates
- ``strategy``: Selection strategy when multiple matches found (SweepStrategy, BestConfidenceStrategy, etc.)
- ``use_cache``: bool, default unset (auto-reuse) - a match cached by an earlier
  target resolution (e.g. a ``wait_until`` check) on an identical target (same
  image/text/position/strategy/offset) is reused automatically, skipping a fresh
  screenshot + CV pass, as long as no *other* target resolution has happened in
  between. Set explicitly to ``false`` to opt out and force a fresh detection for
  this target even when that condition holds. See
  `Reusing a wait_until Match (Performance)`_ below.
- ``offset``: ``{x, y, base}`` shifts the click from an anchor on the matched box.
  ``base`` is one of ``center`` (default), ``top-left``, ``top-right``,
  ``bottom-left``, ``bottom-right``, ``center-left``, ``center-right``,
  ``top-center``, ``bottom-center``. Works for text and image targets (for images
  the box is the matched template at the detected scale).
- ``min_margin``: float 0.0-1.0, image targets only. Accept the selected match only
  if its confidence beats the best *other* candidate (above the confidence floor)
  by at least this much; otherwise the target counts as not found. Unset = no check.
  Candidates below the confidence floor (0.7) are never selected for image targets.

Advanced Text Matching
-----------------------

ADARE supports multiple text matching modes to handle OCR inaccuracies and enable flexible pattern matching.

**Substring Matching (Default)**

Simple case-insensitive substring matching. No configuration needed.

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "Documents"
         description: "Click Documents (case-insensitive substring match)"

**Regex Pattern Matching**

Match text using regular expression patterns.

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "File \\d+"
           text_match:
             mode: regex
             flags: [IGNORECASE]
         description: "Click text matching 'File 1', 'File 2', etc."

**Fuzzy Matching - Missing Characters Mode**

Tolerate missing characters that OCR often fails to detect.

**Allow any character to be missing:**

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "More..."
           text_match:
             mode: fuzzy
             allow_missing_chars: true
             max_missing: 3
         description: "Match 'More' even if any characters are missing"

**Allow only specific characters to be missing (recommended):**

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "More..."
           text_match:
             mode: fuzzy
             allow_missing_chars: "."
             max_missing: 3
         description: "Match 'More' when only dots are missing"

**Allow multiple specific characters to be missing:**

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "Price: $19.99"
           text_match:
             mode: fuzzy
             allow_missing_chars: [".", "$", ":"]
             max_missing: 4
         description: "Match even if dots, dollar sign, or colon are missing"

**Fuzzy Matching - Percentage Similarity Mode**

Match text based on similarity threshold (0.0-1.0), useful for OCR character confusion.

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "Settings"
           text_match:
             mode: fuzzy
             min_similarity: 0.85
         description: "Match 'Settinqs' (OCR confused 'g' with 'q')"

**Combined Regex + Fuzzy Matching**

Use regex patterns with fuzzy tolerance for maximum flexibility.

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "Doc.*ents"
           text_match:
             mode: regex_fuzzy
             flags: [IGNORECASE]
             min_similarity: 0.8
         description: "Flexible pattern with error tolerance"

**Case-Sensitive Fuzzy Matching**

Enable case-sensitive comparison for fuzzy matching.

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "LOGIN"
           text_match:
             mode: fuzzy
             min_similarity: 0.9
             case_sensitive: true
         description: "Case-sensitive fuzzy match for 'LOGIN'"

**Text Match Configuration Fields**

.. list-table::
   :widths: 20 15 65
   :header-rows: 1

   * - Field
     - Type
     - Description
   * - ``mode``
     - string
     - Matching mode: ``substring``, ``regex``, ``fuzzy``, ``regex_fuzzy`` (default: ``substring``)
   * - ``flags``
     - list
     - Regex flags: ``IGNORECASE``, ``MULTILINE``, ``DOTALL``, ``VERBOSE``
   * - ``allow_missing_chars``
     - bool/string/list
     - Allowed missing characters (fuzzy mode): ``true`` (any char), ``"."`` (only dots), ``[".", ","]`` (specific chars)
   * - ``max_missing``
     - int
     - Max missing chars allowed (requires ``allow_missing_chars``)
   * - ``min_similarity``
     - float
     - Minimum similarity ratio 0.0-1.0 (fuzzy mode)
   * - ``case_sensitive``
     - bool
     - Enable case-sensitive matching (default: false)

**Use Cases**

- **Missing dots**: OCR often misses periods, ellipses, decimal points
- **Version numbers**: Use regex to match dynamic version strings (e.g., ``v\\d+\\.\\d+``)
- **Character confusion**: OCR may confuse similar characters (O/0, l/1, rn/m)
- **Partial matches**: Fuzzy matching handles truncated or slightly modified text

Target Selection Strategies
----------------------------

When multiple matches are found for a target, you can use strategies to select which one to click.

**ClosestToStrategy - Find Target Near Another Element**

Click elements based on proximity to reference targets (text or images). Useful when the same icon appears multiple times but you want the one near specific text.

**Find icon closest to text:**

.. code-block:: yaml

   actions:
     - click:
         target:
           image: "delete_icon.png"
           strategy:
             ClosestToStrategy:
               text: "File1.txt"
         description: "Click delete icon nearest to File1.txt"

**Find text closest to image:**

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "OK"
           strategy:
             ClosestToStrategy:
               image: "warning_icon.png"
         description: "Click OK button near warning icon"

**Limit search distance (optimization):**

.. code-block:: yaml

   actions:
     - click:
         target:
           image: "submit_button.png"
           strategy:
             ClosestToStrategy:
               text: "Form Title"
               max_distance: 200
         description: "Click submit button within 200 pixels of form title"

The ``max_distance`` parameter (in pixels):

- Filters out matches beyond the specified distance
- Enables performance optimization by cropping the screenshot before CV processing
- Action fails if no matches found within the distance limit

**Fixed coordinates (backwards compatible):**

.. code-block:: yaml

   actions:
     - click:
         target:
           image: "button.png"
           strategy:
             ClosestToStrategy:
               x: 500
               y: 300
         description: "Click button closest to coordinates (500, 300)"

Add ``max_distance`` if several places look alike. Without it, the click goes to a neighbor when the button at
the position is covered or gone.

**Other Selection Strategies**

- ``SweepStrategy``: Select nth occurrence in reading order (top-to-bottom, left-to-right)
- ``BestConfidenceStrategy``: Select match with highest confidence score (default for images)
- ``TopLeftStrategy``: Select top-left match
- ``TopRightStrategy``, ``BottomLeftStrategy``, ``BottomRightStrategy``: Corner-based selection
- ``LargestStrategy``, ``SmallestStrategy``: Select by bounding box area

**Image without a strategy:** the best match is clicked. If the same picture is on the screen several
times, such as an icon in every row of a list, the top left one is clicked, and the summary of the run
names the image. Use a strategy to say which one you mean.

**Text without a strategy:** a line that is exactly the text wins over a longer line that contains it, so
``text: "Open"`` clicks *Open* and not *Open Recent* above it. Without such a line, any line that contains
the text counts. Of several, the top left one is clicked, and the log warns about it. If only the exact
line may be clicked, use ``text: "^Open$"`` with ``text_match: {mode: regex}``.

**Example with SweepStrategy:**

.. code-block:: yaml

   actions:
     - click:
         target:
           text: "Documents"
           strategy:
             SweepStrategy:
               index: 2
         description: "Click the second occurrence of Documents"

Clicking a Cell
---------------

``cell`` clicks where a row and a column cross. It still finds the cell after the table was scrolled, moved,
or its columns were resized:

.. code-block:: yaml

   actions:
     - click:
         target:
           cell: {row: "report.pdf", column: "Size"}
         description: "Click the size of report.pdf"
     - click:
         target:
           cell: {row: 7, column: B}
         description: "Click B7 in the spreadsheet"

- ``row`` is a text in the row and ``column`` the header above. Each has to be the whole line and to be on
  the screen once; if there are several, the step fails with an error. The click goes to the middle of the
  header in the height of the row text; ``offset`` moves it.
- With a number as row and capital letters as column, ADARE reads the headers of the spreadsheet together
  with its grid lines, and clicks the middle of the cell. It needs three visible rows and columns, and does not
  click if the headers beside a letter or number do not confirm it. This can happen for the last visible column.
- The cell has to be visible: scroll first. Put names that YAML reads as yes/no in quotes (``"NO"``, ``"ON"``).

.. note::

   Playbooks with ``cell`` need this version of ADARE or a newer one.

Reusing a wait_until Match (Performance)
-----------------------------------------

CV detection (image/text matching) can take anywhere from ~200ms to over a second per
attempt. If a ``wait_until`` already confirmed a target is on screen, a following
``click`` on the *identical* target automatically skips re-running detection - no flag
needed:

.. code-block:: yaml

   actions:
     - wait_until:
         condition:
           exists:
             image: "save_button.png"
         timeout: 30.0
     - click:
         target:
           image: "save_button.png"
         description: "Click Save (automatically reuses the wait_until match)"

**Boundary:** the cache is only valid for the single target-resolution attempt
immediately following the one that populated it - it is not a whole-run cache. A
target resolution is any ``exists``/``not_exists`` check inside a ``wait_until`` or
any target lookup performed by an action like ``click``. Non-resolving actions in
between (keyboard input, a pause, a drag by fixed coordinate) do **not** invalidate
the cache, since they never look at the screen for a target - only another target
resolution does, whether or not it targets the same image/text/position/strategy/offset.

**Opt out with** ``use_cache: false`` **when you know the screen changed without
another find running in between** - for example, a keyboard shortcut that closes the
dialog the cached match was found in:

.. code-block:: yaml

   actions:
     - wait_until:
         condition:
           exists:
             image: "save_button.png"
         timeout: 30.0
     - keyboard:
         hotkey: "alt+f4"
         description: "Close the dialog without clicking Save"
     - click:
         target:
           image: "save_button.png"
           use_cache: false
         description: "Force fresh detection - the dialog is gone, don't trust the stale match"

Notes
-----

- Image files should be in the experiment directory
- Text matching uses OCR (Tesseract)
- Coordinates are relative to top-left corner
- Use ``wait_until`` before clicking if element may not be immediately visible - see
  `Reusing a wait_until Match (Performance)`_ above to skip the redundant re-detection

See Also
--------

- :doc:`../flow/wait_until` for waiting on elements
- :doc:`keyboard` for keyboard input
- :doc:`drag` for drag-and-drop operations
