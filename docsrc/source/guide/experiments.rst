***********
Experiments
***********

Experiments are the core units of forensic research in ADARE. They contain automation scripts (playbooks), metadata configuration, and resources needed to conduct reproducible forensic analysis.

Creating Experiments
********************

Create a new experiment in your current project:

.. code-block:: bash

   adare experiment create my-experiment

This creates the experiment directory structure:

.. code-block:: text

   experiments/my-experiment/
   ├── metadata.yml    # Experiment configuration
   ├── playbook.yml    # Automation and validation script
   ├── img/           # Screenshots for GUI automation
   └── shared/        # Experiment-specific resources
       ├── data/      # Test data files
       └── tools/     # Custom tools or scripts

Experiment Metadata
*******************

The ``metadata.yml`` file configures which environments can run this experiment:

Basic Configuration
===================

.. code-block:: yaml
   :caption: experiments/my-experiment/metadata.yml

   environments:
     - ubuntu24043
     - win11

This experiment can run on both Ubuntu 24.04.3 and Windows 11 environments.

Multiple Environment Example
============================

.. code-block:: yaml
   :caption: experiments/cross-platform-test/metadata.yml

   environments:
     - ubuntu24043
     - ubuntu22045
     - win10
     - win11

Advanced Configuration
======================

You can add additional metadata for organization:

.. code-block:: yaml

   environments:
     - ubuntu24043

   description: "Analysis of file deletion artifacts in Ubuntu"
   tags:
     - filesystem
     - deletion
     - trash-analysis

   author: "Forensic Research Team"
   created: "2025-09-15"

Experiment Directory Structure
******************************

Understanding the experiment layout:

Core Files
==========

**metadata.yml**
  Defines which environments can run this experiment

**playbook.yml**
  Contains the automation script with actions, tests, variables, and settings

**img/ directory**
  Screenshots for GUI automation - ADARE matches these images to find interface elements

**shared/ directory**
  Experiment-specific resources:

  - ``shared/data/``: Test files, sample evidence, configuration files
  - ``shared/tools/``: Custom scripts, forensic tools, utilities

Example Structure
=================

.. code-block:: text

   experiments/browser-history-analysis/
   ├── metadata.yml
   ├── playbook.yml
   ├── img/
   │   ├── firefox_icon.png
   │   ├── history_menu.png
   │   └── clear_data_dialog.png
   ├── shared/
   │   ├── data/
   │   │   ├── test_bookmarks.json
   │   │   └── sample_history.sql
   │   └── tools/
   │       ├── browser_analyzer.py
   │       └── history_extractor.sh

Working with Experiments
************************

Listing Experiments
===================

.. code-block:: bash

   # List all experiments in current project
   adare experiment list

   # Filter experiments by tags
   adare experiment list --tags tool:Autopsy,goal:tool-test

   # Show experiment details
   adare experiment info my-experiment

Running Experiments
===================

.. code-block:: bash

   # Development/test run (default: allows modifications, creates fake runs;
   # only the ADARE_TEST_RUNS_KEEP (10) newest per experiment and environment are kept)
   adare experiment run my-experiment -e ubuntu24043

   # Production run (strict integrity checks, creates real runs)
   adare experiment run my-experiment -e ubuntu24043 --production

   # Run on all configured environments
   adare experiment run my-experiment

.. _batch-runs:

Many runs in parallel
=====================

``adare experiment batch`` works through many runs with a queue:

.. code-block:: bash

   # 20 runs on every environment the experiment lists
   adare experiment batch my-experiment --repeat 20

   # Several experiments on one environment, four at a time
   adare experiment batch 'browser_*' my-experiment -e ubuntu24043 --parallel 4

   # Only list what would run
   adare experiment batch my-experiment --repeat 20 --dry-run

* **How many at once.** With ``--parallel auto`` (default) a run starts when the host has CPU, RAM
  and disk left for it. The need is measured from earlier runs of the environment
  (:doc:`host-resources`). ``ADARE_MAX_VMS`` is the upper limit in any case.
* **Failed starts are repeated**, once by default (``--retries``): the VM did not boot, the agent
  could not be installed, the display stayed off. Nothing of the experiment had happened by then.
  The failed run stays listed as failed. **A run whose playbook started is never repeated**, its
  failure is a result.
* **A nearly full disk** (``ADARE_MIN_FREE_DISK_GB``) stops new runs; the running ones finish.
* **Outdated images.** If the image does not hold the current guest agent, every run installs it
  again, which takes minutes. Once a run has shown that, the batch does not start; rebuild the image or
  pass ``--allow-outdated-agent``.
* **Ctrl-C** starts nothing more and lets the running runs wind down; a second one ends their VMs.
* **Output.** Each run's output, its result and ``summary.json`` are in
  ``<project>/.adare/batches/<time>/``.
* **Test mode** keeps the runs of the batch, but the next single test run reduces them to the newest
  ``ADARE_TEST_RUNS_KEEP`` again. Use ``--production`` for runs you want to keep.

Other options of ``adare experiment run`` are passed on with ``--run-option "--capture-pcap"``.

Managing Experiments
====================

.. code-block:: bash

   # Copy experiment for modification
   adare experiment clone my-experiment my-experiment-v2

   # Delete the finished fake (test-mode) runs of an experiment, with their run folders
   # (pending/running fake runs and dev sessions' runs are kept)
   adare experiment clean my-experiment

   # Remove experiment (with its runs and their run folders; --keep-files keeps the files)
   adare experiment remove my-experiment

   # Free disk space: run folders without a database row (dry run; --yes deletes)
   adare runs prune

   # Develop interactively against a live VM
   adare dev start -e ubuntu24043

Best Practices
**************

Experiment Organization
=======================

1. **Descriptive Names**: Use clear, descriptive experiment names

   .. code-block:: bash

      # Good
      adare experiment create windows-registry-artifacts
      adare experiment create chrome-download-analysis

      # Avoid
      adare experiment create test1
      adare experiment create experiment

2. **Environment Compatibility**: Test your experiments on all specified environments

3. **Resource Management**: Keep experiment-specific files in the ``shared/`` directory

4. **Documentation**: Use clear descriptions in metadata and playbook comments

Playbook Structure
==================

Start your playbook with proper documentation:

.. code-block:: yaml

   # Experiment: File Deletion Analysis
   # Purpose: Study how different file deletion methods affect forensic artifacts
   # Environments: Ubuntu 24.04.3
   # Expected Duration: 5-10 minutes

   settings:
     idle: 1.0
     timeout: 600
     screenshot:
       format: "png"
       quality: 95

   # ... rest of playbook

Version Control
===============

Consider version control for experiment development:

.. code-block:: bash

   # Initialize git in project
   git init
   git add experiments/
   git commit -m "Initial experiment setup"

   # Track changes during development
   git add experiments/my-experiment/
   git commit -m "Add GUI automation for file deletion"

Experiment Lifecycle
********************

Development Phase
=================

1. Create experiment structure
2. Develop and test playbook with ``--test`` flag
3. Refine based on results
4. Validate on target environments

Production Phase
================

1. Run final validation
2. Execute without ``--test`` flag (locks experiment)
3. Document results and findings
4. Archive or version for future reference

.. tip::
   **Development vs Production Runs**

   - Use ``--test`` during development to keep modifying the playbook
   - Production runs (without ``--test``) lock the experiment to ensure reproducibility
   - Copy experiments before production runs if you need to continue development

Troubleshooting
***************

Common Issues
=============

**Experiment Won't Start**
  - Check that specified environments exist: ``adare environment list``
  - Verify metadata.yml syntax is correct
  - Ensure VM is accessible and not corrupted

**Playbook Syntax Errors**
  - Validate YAML syntax with an online checker
  - Check for proper indentation (use spaces, not tabs)
  - Verify all referenced variables are defined

**Image Recognition Failures**
  - Update screenshots in ``img/`` directory
  - Use text-based targeting when possible
  - Check image file formats (PNG recommended)

**Environment Mismatches**
  - Ensure experiment is compatible with target environment
  - Check OS version requirements
  - Verify required software is installed in VM

Next Steps
**********

- **Create your first experiment**: Follow the :doc:`/getting-started/tutorial`
- **Learn playbook automation**: See :doc:`/reference/actions`
- **Understand validation**: Explore :doc:`/reference/testfunctions/index`