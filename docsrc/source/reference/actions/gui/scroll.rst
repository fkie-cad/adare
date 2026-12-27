scroll
======

Scroll the screen in a specified direction.

Usage Example
-------------

.. code-block:: yaml

   actions:
     - scroll:
         direction: "down"
         amount: 3
         description: "Scroll down 3 times"

     - scroll:
         direction: "up"
         amount: 1
         description: "Scroll up once"

     # Scroll until something is visible, however long the list is
     - scroll:
         direction: "down"
         amount: 3
         until:
           text: "report.pdf"

Parameters
----------

.. list-table::
   :widths: 20 15 65
   :header-rows: 1

   * - Parameter
     - Type
     - Description
   * - ``direction``
     - string
     - Scroll direction: ``up``, ``down``, ``left``, or ``right`` (required)
   * - ``amount``
     - integer
     - Number of scroll increments (required)
   * - ``until``
     - target
     - Scroll on until this target is visible (optional, see below)
   * - ``description``
     - string
     - Human-readable description (optional)
   * - ``verify``
     - mapping
     - Effect check after the input, one of ``exists: <target>`` / ``not_exists: <target>``; the step fails if it does not hold (optional)
   * - ``verify_timeout``
     - float
     - Seconds to poll ``verify`` (default 3.0)
   * - ``effect``
     - string
     - ``none``: no screen change expected, skips the automatic effect check (see :doc:`/guide/negative-results`)

Scrolling Until Something Is Visible
------------------------------------

A fixed ``amount`` only fits a list of the same length. With ``until``, ADARE does nothing if the target is
visible already. Else it scrolls by ``amount`` first and then on in small steps until the target is visible. ``until`` takes any target: ``text``, ``image``, ``icon`` or
``cell``. If the end is reached first, it goes back the other way, in case the target was passed. The step
fails if the target is not in the list, or after 80 small steps.

Recorded playbooks (``adare dev record``, ``dev agent``, ``dev mcp``) get ``until`` by themselves if the scroll
brought the target of the next click into view.

Notes
-----

- Scroll amount is system-dependent (typically 3-5 lines per increment)
- Useful for navigating long lists or documents
- It scrolls where the pointer is, so click into the list first

See Also
--------

- :doc:`click` for clicking elements
- :doc:`../flow/wait_until` for waiting on elements after scrolling
