### Added

- A project's owner can switch on, for 1 to 30 days, that the AI models may fill gaps in the
  project's research design by themselves. **The switch has no effect yet**: no model can use it
  until later versions add the changes it allows, and the project page says so. It appears only
  with the new setting `autonomy_enabled`, which is off by default and needs `multi_user`. It ends
  by itself on its date, when the project gets another owner, when the account that switched it on
  is disabled, when the server's clock is set back, and when the recovery number is raised, as after
  restoring a backup. It then stays off until the owner switches it on again.
