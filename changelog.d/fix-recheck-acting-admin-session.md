### Fixed

- Adding an operator or resetting a secret from the workbench is refused when the administrator
  signs out of the browser they made the change from, or a control service recovery outdates that
  sign-in, while the new secret is being prepared, even if they are still signed in elsewhere.
