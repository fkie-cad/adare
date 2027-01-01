*******
Actions
*******

Playbooks are the heart of ADARE experiments - YAML files that define automated forensic scenarios through GUI actions, system commands, and validation tests. This comprehensive guide covers everything you need to create effective playbooks.

Getting Started
***************

Every playbook follows this structure:

.. code-block:: yaml

   # Global experiment settings
   settings:
     idle: 1.0              # Default pause between actions
     timeout: 300           # Maximum experiment duration
     screenshot:
       format: "png"
       quality: 95

   # Reusable variables with templating
   variables:
     username:
       type: string
       value: "adare"
       description: "System username"

     evidence_file:
       type: path
       value: "/home/{{username}}/evidence.txt"
       description: "File path for evidence"

   # Validation tests for forensic artifacts
   tests:
     - name: file_exists_check
       description: "Verify evidence file was created"
       function: file_exists
       parameter:
         dst: '{{evidence_file}}'

   # Automation sequence
   actions:
     - command:
         name: "Create Evidence"
         command: "touch {{evidence_file}}"
     - test: file_exists_check

Required Sections
=================

**settings** (Optional)
  Global configuration for the experiment

**variables** (Optional)
  Reusable values with templating support

**tests** (Required)
  Forensic validation definitions

**actions** (Required)
  Sequence of automated interactions

Settings Configuration
**********************

Global Settings
===============

Configure experiment-wide behavior:

.. code-block:: yaml

   settings:
     # Timing configuration
     idle: 1.5                    # Default pause between actions (seconds)
     timeout: 600                 # Max experiment duration (seconds)

     # Screenshot settings
     screenshot:
       format: "png"              # or "jpg"
       quality: 95                # 1-100 (PNG) or 1-100 (JPG)
       on_action: true            # Screenshot after each action
       on_error: true             # Screenshot on failures

     # Test failure handling
     continue_on_test_failure: true # Continue experiment even if tests fail
     auto_pull_on_test_failure: true # Automatically pull files on test failure for analysis

     # Forensic features
     collect_system_info: true      # Capture VM system info (default: true)
     forensic_logging: true         # Generate YAML audit logs and keep small pictures of
                                     # the GUI steps for `adare runs report` (default: true)
     enable_filesystem_diff: true   # Auto snapshots at start/end (default: false)
     export_disk_image: false       # Export overlay disk as merged raw image to
                                     # artifacts/disk/ (e.g. for Autopsy ingestion)
     capture_pcap: false            # Capture outside-world traffic (QEMU only) to
                                     # artifacts/pcap/ via host-side filter-dump
     filter_pcap: true              # After the run, remove ADARE's own traffic
                                     # (agent WebSocket, SMB share) from that pcap;
                                     # rules, counts and the raw capture's sha256
                                     # go to <machine>.pcap.filter.json.
                                     # false keeps the raw capture
     export_memory_dump: false      # Live-dump guest RAM (QEMU only) to
                                     # artifacts/memory/ via QMP dump-guest-memory,
                                     # e.g. for Volatility3 ingestion
     clock_log: true                # Sample the guest clock before/after every action
                                    # into clock.jsonl (offset to host, jumps, timezone)
     effect_check: warn             # Check each GUI action changed the screen near its
                                    # input: off | warn (record + summary) | prove (an
                                    # unchanged or when-skipped action makes later
                                    # negative tests INCONCLUSIVE) | strict (prove +
                                    # fail the step)
                                    # see guide/negative-results

     # GUI automation mode (QEMU only)
     gui_execution_mode: 'auto'     # 'auto' (choose best), 'agent' (VM-based),
                                    # 'host' (CV server)

     # Retry behavior
     retry:
       attempts: 3                # Retry failed actions
       delay: 2.0                 # Delay between retries

     # GUI automation settings
     gui:
       click_delay: 0.1           # Delay after clicks
       type_delay: 0.05           # Delay between keystrokes

     # OCR configuration
     ocr:
       language: "eng"            # Tesseract language code
       confidence: 0.8            # Text matching confidence

     # Performance settings
     performance:
       parallel_tests: false      # Run tests in parallel
       cache_screenshots: true    # Cache images for speed

**Screenshot file size.** Run screenshots (``reporting/screenshots/*.png`` and failure
evidence) are written as captured, then re-encoded losslessly at PNG zlib level 9 in a
background thread. The pixels stay identical and the files get roughly 25-50% smaller. A
file is swapped atomically, and only when the result is smaller. The run waits for pending
jobs before it finishes. Because of this, a file's hash differs from that of the bytes the
guest sent. Set the environment variable ``ADARE_SCREENSHOT_PNG_LEVEL`` to ``0``-``9`` for
another level, or to ``off`` to keep the captured bytes.

Platform-Specific Settings
===========================

.. code-block:: yaml

   settings:
     # Windows-specific
     windows:
       disable_animations: true   # Speed up GUI
       use_win32_api: true       # Native Windows APIs

     # Linux-specific
     linux:
       display: ":0"             # X11 display
       window_manager: "gnome"   # Desktop environment

Variables and Templating
************************

Variable Types
==============

Define typed variables for better validation:

.. code-block:: yaml

   variables:
     # String variables
     username:
       type: string
       value: "forensics"
       description: "System username for testing"

     # Path variables (with validation)
     evidence_dir:
       type: path
       value: "/home/{{username}}/evidence"
       description: "Directory for storing evidence"

     # Integer variables
     file_count:
       type: integer
       value: 5
       description: "Number of test files to create"

     # Boolean variables
     cleanup_after:
       type: boolean
       value: true
       description: "Clean up test files after experiment"

     # List variables
     test_files:
       type: list
       value:
         - "document1.pdf"
         - "spreadsheet.xlsx"
         - "presentation.pptx"
       description: "Files to test deletion behavior"

Template Syntax
===============

ADARE uses Jinja2 templating for dynamic content:

.. code-block:: yaml

   variables:
     base_path: "/home/adare"
     username: "forensics"
     case_id: "CASE-2025-001"

   actions:
     # Basic variable substitution
     - command:
         command: "mkdir {{base_path}}/{{case_id}}"

Automatic Variables
===================

ADARE provides automatic variables based on VM configuration (no declaration needed):

**User Variables:**

- ``adare_username`` - Target VM username
- ``adare_user_home`` - User home directory (/home/user or C:/Users/user)
- ``adare_user_documents`` - Documents folder
- ``adare_user_desktop`` - Desktop folder
- ``adare_user_downloads`` - Downloads folder

**System Variables:**

- ``adare_os`` - Operating system ('windows' or 'linux')
- ``adare_temp_dir`` - Temporary directory (/tmp or C:/Windows/Temp)
- ``adare_system_drive`` - Windows system drive (C:)
- ``adare_root_dir`` - Linux root directory (/)

**Shared Mount Variables:**

- ``adare_shared`` - Experiment-level shared directory mount
- ``adare_shared_data`` - Experiment shared data mount
- ``adare_shared_tools`` - Experiment shared tools mount
- ``adare_project_shared`` - Project-level shared directory mount
- ``adare_project_shared_data`` - Project shared data mount
- ``adare_project_shared_tools`` - Project shared tools mount
- ``adare_run_dir`` - Run directory mount

These variables can be overridden by defining them in the ``variables`` section.

Variable Scope & Persistence
=============================

Variables created in loops and blocks persist to parent scope:

.. code-block:: yaml

   actions:
     - loop:
         times: 3
         actions:
           - save_variable:
               name: "var_{{index}}"
               value: "value_{{index}}"

     # Variables var_0, var_1, var_2 still accessible
     - command:
         command: "echo '{{var_0}} {{var_1}} {{var_2}}'"

**Dynamic Variable Naming:**

.. code-block:: yaml

   - loop:
         items: ["alpha", "beta", "gamma"]
         item_var: name
         actions:
           - save_timestamp:
               variable: "timestamp_{{name}}"  # Creates timestamp_alpha, etc.

Variable Filters
================

.. warning::
   **Variable Filter Validation Limitation**

   Variable filters currently have **limited validation** during playbook parsing. Filter syntax errors or incorrect parameters may only be discovered during experiment execution, potentially causing failures mid-experiment.

   **Recommendation**: Test playbooks thoroughly in test mode (the default) before using ``--production`` flag

ADARE supports powerful filters for data transformation:

**Date and Time Filters**

.. code-block:: yaml

   variables:
     current_time:
       type: timestamp
       value: "{{ now() }}"

   tests:
     - name: check_modification_time
       function: standard.file_timestamps
       parameter:
         dst: "/evidence/test.txt"
         timestamp_type: modified
         comparison_type: after
         # Format the saved time the way time_format reads it
         expected_time: "{{ current_time | format('%Y-%m-%d %H:%M:%S') }}"
         time_format: "%Y-%m-%d %H:%M:%S"

**Available Date/Time Filters:**

- ``format(pattern)``: Format timestamp using strftime patterns
- ``tolerance(+seconds, -seconds)``: Add time range for flexible matching
- ``timezone(tz)``: Convert to specified timezone (e.g., "UTC", "America/New_York")
- ``localtime(bool)``: Interpret timestamp as local time if true

.. code-block:: yaml

   variables:
     deletion_time: "2025-09-10T10:30:00"

   actions:
     - save_timestamp:
         variable: actual_deletion

   tests:
     - name: verify_deletion_time
       function: json.value_matches
       parameter:
         dst: "/evidence/deleted.json"
         key_path: deleted_at
         # the artifact's value must lie within 5 s of the time saved during the run
         expected_value: "{{ actual_deletion | tolerance(5, -5) }}"

Test Definitions
****************

Basic Test Structure
====================

.. code-block:: yaml

   tests:
     - name: file_created_successfully
       description: "Verify the evidence file was created"
       function: file_exists
       parameter:
         dst: "/evidence/test.txt"

Failure Evidence and ``on_failure``
===================================

When an action fails (target not found, ``wait_until`` timeout, command error) the playbook
stops at that action. ADARE keeps what the screen showed, in ``<run>/reporting/failure/``:

- ``aNN_last_search.png``: the screenshot the target resolver last searched
- ``aNN_screen.png``: a fresh screenshot after the failure (omitted if identical)
- ``aNN_ocr.json``: the full OCR dump of that screenshot
- ``aNN_failure.json``: the action, every target it refers to (with offset, strategy,
  ``text_match``), the error message and the target of the last search (the failing inner
  step for a ``block``/``loop``)

``NN`` is the 1-based index of the action in the playbook. Set ``ADARE_FAILURE_EVIDENCE=0``
to turn this off. Assertion (``test:``) failures do not produce a screenshot.

An optional playbook-level ``on_failure:`` list holds steps that run **once**, after the
first failure that stops the playbook and before the run ends, for example to collect more
evidence or to exit the application cleanly:

.. code-block:: yaml

   actions:
     - click:
         target: {text: "File"}
     - wait_until:
         condition: {exists: {text: "New Window"}}
   on_failure:
     - screenshot:
         name: after_failure
     - pull:
         src: "{{ adare_user_documents }}/session.log"
     - keyboard:
         combination: [ctrl, q]

``on_failure`` steps are validated like normal steps (``adare exp playbook validate``) and
can use any variable the playbook defines. They never change the run's failed status or its
counts; a failing step is logged and the remaining steps still run. No ``on_failure`` list
means nothing runs after a failure, exactly as before.

.. _popups:

Pop-ups
=======

Some windows appear in one run and not in the next: an update notice, a tip of the day. The
playbook-level ``popups:`` list says how to close them, wherever they appear:

.. code-block:: yaml

   popups:
     - when: {exists: {text: "Update available"}}
       actions:
         - click:
             target: {text: "Later"}
       max: 3
   actions:
     - click:
         target: {text: "File"}

ADARE looks for them **only when a step does not find its target**: the target of a click, drag,
scroll or goto, what a ``verify`` asks for, or the condition of a ``wait_until``. A run without a
pop-up therefore searches nothing extra. After the ``actions`` of a rule, the step searches again; a
``wait_until`` gets its full time again.

- ``when``: any condition of :doc:`actions/flow/wait_until`
- ``actions``: the steps that close the window. They do not look for pop-ups themselves
- ``max``: how often the rule may run in one run (default: 3). After that the step fails

The log names each rule that ran, and the result of the step has it in ``popups``. Tests and the
``when`` of a ``block`` never close anything: for them, a target that is not there is an answer.
In a playbook with several machines, a rule runs on the machine of the step.

Test Failure Handling
======================

**Auto-Pull on Test Failure**

When ``auto_pull_on_test_failure`` is enabled (default: ``true``), ADARE automatically pulls all files mentioned in pull actions when any test fails. This provides valuable forensic data for failure analysis:

.. code-block:: yaml

   settings:
     auto_pull_on_test_failure: true  # Pull files for failure analysis (default)
     continue_on_test_failure: true   # Continue after test failures

   actions:
     - command:
         command: "echo 'log entry' > /var/log/app.log"
     - pull:
         src: "/var/log/app.log"
         description: "Application logs"
     - test: validate_log_content

If ``validate_log_content`` fails, ADARE will automatically pull ``/var/log/app.log`` to the artifacts directory for analysis, even if the explicit pull action hasn't been reached yet.

Key behaviors:

* Auto-pull only triggers once per experiment execution
* Files are pulled with variable resolution applied
* Failed auto-pulls are logged but don't cause experiment failure
* Auto-pulled files are stored in the standard artifacts directory

**Expect Test to Fail**

Use ``expect_to_fail`` when testing negative conditions:

.. code-block:: yaml

   tests:
     - name: file_should_not_exist
       description: "Verify file was deleted completely"
       function: file_exists
       expect_to_fail: true    # Test passes if function fails
       parameter:
         dst: "/evidence/deleted.txt"

     - name: invalid_registry_key
       description: "Confirm registry key doesn't exist"
       function: windows.registry_key_exists
       expect_to_fail: true
       parameter:
         key: "HKEY_CURRENT_USER\\Software\\NonExistentApp"

``expect_to_fail`` inverts only a pass or a failure. A test that cannot be evaluated (the
file is missing, a glob matches no file or several, the content cannot be parsed) ends
with an error, and an error stays an error. To assert that a file is gone, use
``standard.file_does_not_exist`` (or ``file_exists`` with ``expect_to_fail``), not a
content test with ``expect_to_fail``.

**Continue on Test Failure**

Configure behavior when tests fail:

.. code-block:: yaml

   settings:
     continue_on_test_failure: true  # Don't stop experiment on test failures

   tests:
     - name: optional_check
       description: "This test might fail, but experiment continues"
       function: file_exists
       parameter:
         dst: "/optional/file.txt"

Custom YAML Tags
================

Use custom tags in test parameters for precise matching:

.. code-block:: yaml

   tests:
     - name: exact_match
       function: csv.contains_line
       parameter:
         dst: /home/user/data/export.csv
         entry: [!s "exact text", !re "^[a-z]+$"]  # Exact string, then regex

     - name: path_match
       function: file_exists
       parameter:
         dst: !path "/home/user"     # Path comparison

     - name: wildcard_match
       function: json.value_matches
       parameter:
         dst: /home/user/data/settings.json
         key_path: session.id
         expected_value: !reALL       # Match any value

     - name: timestamp_match
       function: json.value_matches
       parameter:
         dst: /home/user/data/settings.json
         key_path: lastDeleted
         expected_value: !timestamp
           timestamp: "{{deletion_time}}"
           tolerance: 5
           timezone: "UTC"

**Available Tags:**

- ``!s`` - Exact string match
- ``!re <pattern>`` - Regex pattern match
- ``!path`` - Path exact match
- ``!reALL`` - Wildcard (match any value)
- ``!timestamp {timestamp, tolerance, timezone, format}`` - Timestamp with tolerance: a number
  ``n`` allows ``n`` seconds either way; a list ``[a, b]`` bounds *expected minus actual*, so
  ``[-5, 10]`` accepts an artifact time from 10 s before to 5 s after the expected one. Anything
  else is a playbook load error.
- ``!timestamp {after, before, precision, localtime, format}`` - Timestamp inside a measured interval
- ``epoch`` / ``unit`` on either form - the artifact stores the time as a number (see below)

**Timestamps inside a measured interval:** instead of guessing a ``tolerance``, bracket the
action with two ``save_timestamp`` actions (they read the guest clock) and require the artifact's
time to lie between them. ``precision`` widens the interval by the artifact's storage granularity
(e.g. ``1`` for whole seconds, ``2`` for FAT). ``localtime: true`` marks artifacts that store the
guest's local time without an offset; they are read in the guest's timezone, measured right before
the test, never the host's. For a file's own MACB times use ``standard.file_timestamps`` with
``comparison_type: between`` and the same two variables.

.. code-block:: yaml

   tests:
     - name: trashbin_check
       function: csv.contains_line
       parameter:
         dst: '{{trashbin_csv}}'
         entry:
           - !re '.*'
           - '$I'
           - 'C:\Users\{{username}}\Documents\testfile.txt'
           - !re '.*'
           - !timestamp
             after: '{{deleted_after}}'
             before: '{{deleted_before}}'
             precision: 1
             format: '%Y-%m-%d %H:%M:%S'

   actions:
     - save_timestamp: {variable: deleted_after}
     - click: {target: {text: "Delete"}}
     - save_timestamp: {variable: deleted_before}
     # ... export the Recycle Bin with RBCmd to trashbin_csv ...
     - test: trashbin_check

**Numeric timestamps:** many artifacts store a time as a number of units since a fixed date
(an integer column in a SQLite database, a number in a JSON file). ``epoch`` names the date the
count starts from (1 January of ``1970``, ``1601`` or ``2001``, UTC; default ``1970``) and ``unit``
what one step is (``s``, ``ms``, ``us``, ``ns`` or ``100ns``; default ``s``). The artifact value may
be an integer or a string of digits; a fraction is allowed (a ``REAL`` column counting seconds).
Values are converted exactly down to the microsecond, finer digits are cut off. Both options work
with ``tolerance`` and with ``after``/``before``, and need one of them; an invalid ``epoch`` or
``unit`` is an error when the playbook is loaded. With ``localtime: true`` the converted value is
read as the guest's local wall time instead of UTC. An artifact value that is not a number fails
the comparison.

.. list-table:: Common numeric timestamp formats
   :widths: 50 15 15 20
   :header-rows: 1

   * - Format
     - ``epoch``
     - ``unit``
     - 2024-01-02 03:04:05 UTC
   * - Unix time in seconds
     - ``1970``
     - ``s``
     - 1704164645
   * - Unix time in milliseconds
     - ``1970``
     - ``ms``
     - 1704164645000
   * - Unix time in microseconds
     - ``1970``
     - ``us``
     - 1704164645000000
   * - Unix time in nanoseconds
     - ``1970``
     - ``ns``
     - 1704164645000000000
   * - Windows FILETIME
     - ``1601``
     - ``100ns``
     - 133486382450000000
   * - Microseconds since 1601 (used by some browser databases)
     - ``1601``
     - ``us``
     - 13348638245000000
   * - Apple / Core Data reference date (seconds since 2001)
     - ``2001``
     - ``s``
     - 725857445

.. code-block:: yaml

   tests:
     - name: created_time
       function: json.value_matches
       parameter:
         dst: /home/user/data/items.json
         key_path: items[0].created      # e.g. 133486382450000000
         expected_value: !timestamp
           after: '{{created_after}}'
           before: '{{created_before}}'
           epoch: 1601
           unit: 100ns

Actions Reference
*****************

For detailed action documentation, see :doc:`actions/index`.

This section provides a quick overview. For comprehensive documentation of all actions organized by category, refer to the full actions reference.

Quick Action Overview
=====================

.. list-table::
   :widths: 25 75
   :header-rows: 1

   * - Action Type
     - Description
   * - :doc:`/reference/actions/gui/index`
     - Click, keyboard input, drag-and-drop, scrolling
   * - :doc:`/reference/actions/command/index`
     - Shell command execution with output capture
   * - :doc:`/reference/actions/test/index`
     - Execute forensic validation tests
   * - :doc:`/reference/actions/flow/index`
     - Delays, loops, conditional execution, branching
   * - :doc:`/reference/actions/variable/index`
     - Save timestamps and computed values
   * - :doc:`/reference/actions/file/index`
     - File transfer and filesystem tracking
   * - :doc:`/reference/actions/debug/index`
     - Interactive pauses and screenshots

**For complete action reference with all parameters and examples, see:**

.. toctree::
   :maxdepth: 1

   /reference/actions/index

Best Practices
**************

Playbook Organization
=====================

**Group Related Actions**

.. code-block:: yaml

   actions:
     # Setup phase
     - block:
         name: "Evidence File Setup"
         actions:
           - command: {command: "mkdir /evidence"}
           - command: {command: "touch /evidence/test.txt"}
           - test: file_created_successfully

     # Execution phase
     - block:
         name: "File Deletion Test"
         actions:
           - click: {target: {text: "test.txt"}}
           - keyboard: {combination: ["delete"]}
           - save_timestamp: {variable: "deletion_time"}

     # Validation phase
     - block:
         name: "Artifact Verification"
         actions:
           - test: file_deleted_from_original_location
           - test: file_exists_in_trash_bin
           - test: trash_metadata_correct

Troubleshooting
***************

When experiments fail or behave unexpectedly, detailed logs can help identify issues:

Run Directory Logs
==================

Each experiment run creates a dedicated log directory:

**Location:** ``<project>/runs/<experiment_name>/<timestamp>/logs/``

**adare.log**
  Main ADARE application log containing experiment setup, VM lifecycle, integrity checks, and detailed error messages

**adarevm.log**
  Guest VM agent logs with GUI action execution, target detection results, and WebSocket communication status

**mcp_gui.log**
  Computer vision server logs with screenshot analysis, target recognition, and GUI element detection

These logs are created automatically when running experiments (controlled by ``--no-runlog`` flag).