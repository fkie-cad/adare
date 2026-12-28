********
Dev Mode
********

What is Dev Mode
================

Dev mode provides persistent VM sessions for iterative playbook development. Instead of running full experiments that boot a VM, execute a playbook, and shut down, dev mode keeps a VM running so you can execute playbook steps interactively, inspect results, and refine your automation in real time.

This is essential for developing and debugging playbooks. Without dev mode, every small change would require a full experiment cycle -- boot the VM, install the agent, run the playbook, and shut down. Dev mode eliminates that overhead by maintaining a long-lived session with checkpoints you can restore to when something goes wrong.

Dev mode reuses the standard experiment run infrastructure (VM lifecycle, WebSocket communication, playbook controller) but wraps it in an interactive facade that keeps the VM alive between commands.


Starting a Session
==================

Start a dev mode session with ``adare dev start``:

.. code-block:: bash

   adare dev start -e ubuntu24043

This boots the VM, installs the guest agent, connects via WebSocket, and creates a base checkpoint. The session stays running until you explicitly stop it.

Options
-------

``-e, --environment`` (required)
   Name of the environment (VM) to use.

``-p, --project``
   Project name or path. Defaults to the current directory.

``--gui-mode``
   GUI execution mode: ``auto`` (default), ``agent`` (WebSocket-based), or ``host`` (QMP for QEMU).

``--vm-memory``
   VM RAM in MB. Defaults to 4096 for Linux, 8192 for Windows.

``--vm-cpus``
   VM CPU count. Defaults to 4.

``--shared-dir``
   Mount shared directories between host and guest. Format: ``HOST_PATH:VM_PATH``. Can be specified multiple times. The host directory is created automatically if it does not exist.

``--debug-screenshots``
   Save screenshots for debugging during execution.

.. code-block:: bash

   # Start with custom VM resources
   adare dev start -e win11 --vm-memory 8192 --vm-cpus 8

   # Start with a shared directory
   adare dev start -e ubuntu24043 --shared-dir /tmp/testdata:/mnt/data

   # Start in a specific project
   adare dev start -e ubuntu24043 -p my-forensics-project

Once the session starts, you receive a session ID. If only one session is running, subsequent commands auto-detect it, so you do not need to specify ``-s <session_id>`` every time.


Executing Playbooks
===================

Run a complete playbook in the current session:

.. code-block:: bash

   adare dev playbook -f playbook.yml

The playbook is executed using the same engine as ``adare experiment run``, but within your persistent dev session. Variables carry over between executions, and the VM state is preserved.

Playbook Options
----------------

``-f, --file``
   Path to a playbook YAML file.

``-u, --url``
   Load a playbook from a URL.

``--stdin``
   Read the playbook from standard input.

``--restore``
   Restore to the initial checkpoint before execution. Useful for running a playbook from a clean state without manually resetting.

``--indices``
   Select specific action indices to execute. Supports ranges, comma-separated values, and the special tokens ``S`` (start, i.e. index 1) and ``E`` (end, i.e. the last action).

``-s, --session``
   Session ID. Auto-detected if only one session is running.

Index Selection Examples
------------------------

The ``--indices`` option lets you run subsets of a playbook:

.. code-block:: bash

   # Run only actions 1 through 5
   adare dev playbook -f playbook.yml --indices "1-5"

   # Run actions 3, 7, and 10
   adare dev playbook -f playbook.yml --indices "3,7,10"

   # Run from the start through action 5
   adare dev playbook -f playbook.yml --indices "S-5"

   # Run from action 10 to the end
   adare dev playbook -f playbook.yml --indices "10-E"

   # Run the entire playbook (equivalent to no --indices)
   adare dev playbook -f playbook.yml --indices "S-E"

   # Combine ranges and individual indices
   adare dev playbook -f playbook.yml --indices "1-3,7,15-E"

The tokens ``S`` and ``E`` are case-insensitive (``s`` and ``e`` work too). All indices are 1-based.


Executing Individual Actions
============================

Run a single action without a full playbook:

.. code-block:: bash

   # From an inline YAML string
   adare dev action -y "action: click_icon
   parameter:
     icon: firefox.png"

   # From a YAML file
   adare dev action -i action.yml

   # From standard input
   echo "action: wait
   parameter:
     seconds: 5" | adare dev action --stdin

This is useful for testing one action at a time during development. The action is executed in the current session context with access to all session variables.

Action Options
--------------

``-y, --yaml``
   Inline YAML string defining the action.

``-i, --input``
   Path to a YAML file containing the action.

``--stdin``
   Read the action definition from standard input.

``-s, --session``
   Session ID. Auto-detected if only one session is running.


Checkpoints
===========

Checkpoints are live VM snapshots that capture the full state of the virtual machine, including memory, disk, and session variables. They allow fast iteration: create a checkpoint before risky actions, and restore it when things go wrong.

Creating Checkpoints
--------------------

.. code-block:: bash

   adare dev checkpoint create before-install
   adare dev checkpoint create after-setup -d "Setup complete, ready for tests"

The ``-d, --description`` option adds a human-readable description to the checkpoint.

Listing Checkpoints
-------------------

.. code-block:: bash

   adare dev checkpoint list

Displays a table with checkpoint names, descriptions, creation timestamps, variable counts, and file sizes.

Restoring Checkpoints
---------------------

.. code-block:: bash

   adare dev checkpoint restore before-install

Restores the VM to the exact state at the time the checkpoint was created, including all variable values.

Removing Checkpoints
--------------------

.. code-block:: bash

   adare dev checkpoint remove cleanup-point

Removes the checkpoint and its associated snapshot files from disk.


Reset
=====

Reset commands restore the session to a known state. There are two types of reset:

Soft Reset
----------

.. code-block:: bash

   adare dev reset soft

Resets session variables only. The VM state is untouched. This is nearly instantaneous (less than 1 second) and is useful when you want to clear variable state without waiting for a full VM restore.

Hard Reset
----------

.. code-block:: bash

   adare dev reset hard

Performs a full VM restore to the initial base checkpoint. This resets both the VM state and all variables. Takes 10--30 seconds depending on the VM size. Use this when you need a completely clean slate.


CV Server Management
====================

The computer vision (CV) server handles GUI element detection -- finding icons, text, and UI components in screenshots. You can manage it independently during dev sessions.

Starting or Restarting
----------------------

.. code-block:: bash

   # Start/restart with default settings
   adare dev cv start

   # Enable debug logging
   adare dev cv start --debug

   # Disable debug logging
   adare dev cv start --no-debug

   # Set a custom debug output directory
   adare dev cv start --debug -o /tmp/cv-debug

Stopping
--------

.. code-block:: bash

   adare dev cv stop


Session Management
==================

Listing Sessions
----------------

.. code-block:: bash

   # List all sessions
   adare dev list

   # Filter by project
   adare dev list -p my-project

Displays a table with session IDs, experiment/environment names, status, action counts, and creation timestamps.

Showing Session State
---------------------

.. code-block:: bash

   adare dev state

Shows detailed session information including current variables, available checkpoints, execution statistics, and VM status.

Resuming Sessions
-----------------

Stopped sessions can be resumed without losing state:

.. code-block:: bash

   # Resume the most recently stopped session
   adare dev resume

   # Resume a specific session by ID
   adare dev resume 01K72QABC123

On resume, the VM is restarted and all variables and checkpoints are preserved.

Stopping Sessions
-----------------

.. code-block:: bash

   # Stop session (preserves resources for later resume)
   adare dev stop

   # Stop and remove all resources (VM, snapshots, database entries)
   adare dev stop --rm

   # Alternatively, use the remove command
   adare dev remove

Without ``--rm``, the session can be resumed later. With ``--rm``, the session and all its resources are permanently deleted.

Cleaning Up Stale Sessions
---------------------------

.. code-block:: bash

   adare dev cleanup
   adare dev cleanup -p my-project

Removes sessions that are in an inconsistent state (e.g., the VM was deleted externally).

Updating Test Functions
-----------------------

When you modify test function code on the host, push the changes to the running VM:

.. code-block:: bash

   adare dev update-testfunctions

This repackages the test files from the host and uploads them to the VM. The guest agent extracts them and uses the updated code for subsequent test executions.

.. _dev-record:

Recording Your Own Session
==========================

``adare dev record`` lets you do the steps yourself and writes a playbook that repeats them:

.. code-block:: bash

   adare dev record -o experiments/open-case/playbook.yml --goal "open a case and save it"

Work in the VM window, then press ``Ctrl+C`` in the terminal. QEMU logs the inputs, and ADARE watches
the screen from the host (QEMU only). While you work nothing runs in the guest; before and after it, the
ADARE agent lists the files of the user.

What you did freely is turned into steps that do not depend on your timing or on positions:

- **Targets are images**, cut from the screen before the pointer came near, so that no highlight or
  tooltip is in them. A crop grows until only one place on the screen looks like it, and the search of a replay has
  to find it at your click. Otherwise ADARE tries other crops, and warns if none works.
- **Text helps where images do not.** Rows of a list, equal checkboxes and empty cells look alike. ADARE
  then clicks the text on the place or the name below an icon, names the ``cell`` by its row and column (tables with a header,
  spreadsheets), or goes from the text in the same line to it, so the step still works
  after the list scrolled. It uses only text that is on the screen once, that is read the same twice, and
  that does not change by itself like a time. Otherwise it keeps the image.
- **Scrolling has a goal.** If the next target only came into view by scrolling, the step gets ``until`` and
  scrolls as far as it takes, also if the list is longer or shorter in the replay.
- **Empty places** (an empty document) are clicked at a distance from the nearest place that has something to see.
- **Pauses become checks.** ADARE looks for what appeared in the pause and gives a replay three times
  as long. Time to think is dropped. Only after a step that nothing can check does a replay pause, for 2.5 seconds.
- **Places that look alike** are told apart by their position. A replay waits until the place is visible and never
  takes the one beside it, for example when a pop-up covers it.
- **Each check can fail.** A picture is only used as a check if a search does not find it on the screen
  before the step, and if it shows no time or size. If no picture passes, a new text is checked, such as
  ``"log_114.txt" selected``. A step for which neither exists is listed as not checked.
- **Changed files become tests.** For up to 5 files that you created or deleted, the playbook gets
  ``standard.file_exists`` and ``standard.file_does_not_exist`` tests. Hidden folders and ``AppData`` are left out.
- **Typed text is looked for in the files.** If a text file that you created or changed has got what you typed, the
  playbook tests it with ``standard.file_content_contains``. A changed file must have grown by the length of the text.
- **Typed text is one step**, without the typos you corrected.

ADARE then restores the VM and replays the playbook (``--replays``, default 3), and rates it. A replay
that ran through but created, deleted or changed other files than you did counts as failed, and the
differences are listed. The agent's playbooks get the same rating:

.. code-block:: text

   How reproducible is it?
     ✓ Each target is unique on its screen
     ✓ Steps wait for the screen
     ~ The effect of each step is checked: not for step 6
     ✓ The goal is checked at the end: 2 tests
     ✓ It works again from the same start: 3 of 3 replays worked

What a playbook cannot repeat is listed as a warning, such as ``Ctrl`` held during a click.

The raw recording stays beside the playbook in ``<name>_recording``. ``adare dev record --from <folder>
-o <playbook>`` converts it again without a VM.

.. warning::

   The raw recording and the playbook hold everything you type, also passwords, and the recording
   holds pictures of the screen. Look at them before you share them.

GUI Agent
=========

``adare dev agent`` drives the running session VM toward a natural-language goal
using a vision LLM: it screenshots the screen, asks the model for the next
action, executes it over the VM's input primitives, and (with ``-o``) records a
replayable playbook. It uses the configured vLLM endpoint (``ADARE_VLLM_*``;
works with Ollama Cloud or a local Ollama model).

.. code-block:: bash

   adare dev agent --goal "open the Files app and go to Documents"
   adare dev agent -s <id> --goal "..." -o experiments/files.play.yaml

Agent Options
-------------

``--goal`` / ``--goal-file``
   The natural-language goal, inline or read from a file.

``-o, --out``
   Record a replayable playbook to this path. Per-step screenshots are also
   written live under ``<out-stem>_run/steps/``.

``--max-steps`` / ``--stall-limit``
   Override the agent's step budget and its "screen unchanged" stall budget.

``--step`` / ``--interactive``
   Pause before each action to approve, skip, or stop it (see below).

``-s, --session``
   Session ID. Auto-detected if only one session is running.

Interactive Step-Through (``--step``)
-------------------------------------------

By default the agent runs the whole perceive → decide → act loop autonomously to
completion. With ``--step`` (alias ``--interactive``) it pauses **after** the
model proposes each action and **before** it executes, showing the proposed
action and prompting for a choice on the terminal:

.. code-block:: text

   ╭───────────────────── Confirm action ─────────────────────╮
   │ Step 3 — CLICK  "the testfile.txt desktop icon"  @ (725, 352) │
   │ reason: select the file icon before pressing Delete           │
   ╰───────────────────────────────────────────────────────────────╯
   [a]pprove / [s]kip / [q]uit / [c]ontinue (run rest autonomously) >

- **approve** (``Enter`` or ``a``) -- execute the action and record it as normal.
- **skip** (``s``) -- do not execute or record; the agent is told it skipped and
  re-plans on the next step (so it tries something else).
- **quit** (``q``) -- finalize the playbook recorded so far and stop cleanly.
- **continue** (``c``) -- disable the gate and run the rest autonomously.

The ``done`` action is gated too, so you stay in control of *when the goal is
finished*: approve it to finish, or skip it to make the agent keep working.

.. code-block:: bash

   adare dev agent -s <id> --step \
     --goal "Delete testfile.txt from the Desktop by selecting its icon and pressing Delete." \
     -o experiments/delete-file.play.yaml

This composes with everything else: approved clicks still get tightened crops
from the optional grounding backend, and the recorded playbook still replays
deterministically with no LLM.

Watching the VM Live
--------------------

Interactive mode is most useful when you can *see* the desktop react. The dev VM
already serves its screen over SPICE, so you can attach a passive viewer while
the agent runs -- look, but don't touch (moving the host mouse or keyboard in
that window fights the agent for control).

.. code-block:: bash

   # Find the SPICE display for the session VM
   virsh -c qemu:///session domdisplay <vm-domain>

   # Attach a viewer (either works):
   virt-manager -c qemu:///session          # then double-click the running domain
   remote-viewer spice://127.0.0.1:5900     # needs virt-viewer (brew install virt-viewer)

If you would rather follow along in files, the per-step screenshots under
``<out-stem>_run/steps/step_NNN.png`` are written as each step runs.

Optional: Element Grounding
---------------------------

When ``ADARE_LOCATE_URL`` points at a running LocateAnything grounding sidecar,
approved click crops start as the true element bounding box instead of a
small box around the click point, making the recorded playbook more robust on
replay. Grounding is best-effort -- a miss falls back to that box and never
aborts the run. Omit the variable to disable it.

Replaying a Recorded Run
------------------------

A run recorded with ``-o`` replays deterministically -- no LLM, no pauses:

.. code-block:: bash

   adare dev playbook -s <id> -f experiments/delete-file.play.yaml


Batch Execution
===============

Run multiple playbooks in sequence with automatic checkpoint restoration between each:

.. code-block:: bash

   # Run specific playbooks
   adare dev playbook-batch playbook1.yml playbook2.yml

   # Use glob patterns
   adare dev playbook-batch experiments/*/playbook.yml
   adare dev playbook-batch playbooks/test_*.yml

A base checkpoint is created before execution. After each playbook completes, the VM is restored to this checkpoint, ensuring each playbook starts from the same clean state.

Batch Options
-------------

``--checkpoint-name``
   Name for the base checkpoint. Defaults to ``batch_base``.

``--timeout``
   Checkpoint restore timeout in seconds. Defaults to 120.

``-s, --session``
   Session ID. Auto-detected if only one session is running.


Command Aliases
===============

For convenience, dev mode provides short aliases:

- ``adare dev l`` is equivalent to ``adare dev list``
- ``adare dev res`` is equivalent to ``adare dev reset``
- ``adare dev cp`` is equivalent to ``adare dev checkpoint``


Tips and Workflow Patterns
==========================

Iterative Playbook Development
------------------------------

A typical workflow for building a new playbook:

1. Start a dev session: ``adare dev start -e ubuntu24043``
2. Create a checkpoint at the clean state: ``adare dev checkpoint create clean``
3. Test individual actions: ``adare dev action -y "action: click_icon ..."``
4. When a sequence works, add it to your playbook file
5. Run the playbook to verify: ``adare dev playbook -f playbook.yml``
6. If something goes wrong, restore: ``adare dev checkpoint restore clean``
7. Refine and repeat

Incremental Checkpointing
--------------------------

Use checkpoints as save points during long playbook development:

.. code-block:: bash

   adare dev checkpoint create step1-app-installed
   # ... develop more actions ...
   adare dev checkpoint create step2-configured
   # ... something breaks ...
   adare dev checkpoint restore step2-configured

Testing Subsets of Actions
--------------------------

When debugging a specific part of a playbook, use index ranges to skip actions you know work:

.. code-block:: bash

   # Skip setup (actions 1-10), run only the problematic section
   adare dev playbook -f playbook.yml --indices "11-15"

Using Shared Directories
-------------------------

Share files between host and guest in real time:

.. code-block:: bash

   adare dev start -e ubuntu24043 --shared-dir ./test-data:/mnt/shared

Files placed in ``./test-data`` on the host appear immediately at ``/mnt/shared`` inside the VM, and vice versa. This is useful for transferring test data, collecting artifacts, or sharing scripts.

Session Auto-Detection
----------------------

When only one dev session is running, all commands auto-detect it. You only need to specify ``-s <session_id>`` when multiple sessions are active:

.. code-block:: bash

   # These work when one session is running:
   adare dev state
   adare dev playbook -f playbook.yml
   adare dev checkpoint create my-save

   # With multiple sessions, specify the target:
   adare dev state -s 01K72QABC123


.. seealso::

   :doc:`/guide/experiments`
      Experiment structure and configuration

   :doc:`/guide/mcp-authoring`
      Author playbooks by natural language with an external harness (``adare dev mcp``)

   :doc:`/reference/actions`
      Available playbook actions

   :doc:`/reference/cli`
      Full CLI reference
