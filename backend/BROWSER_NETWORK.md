# Playwright request transport

Publisher search navigation uses Chrome's native network transport, guarded by
SafeNavigator before each request. The existing public-network proxy validates
and pins public destinations. URL safety and redirect checks remain enabled.

This preserves the earlier fix that replaced route.fetch/fulfill in the placement
search path. The unrelated plain screenshot endpoint retains its existing
implementation. Removing the visible/extension experiments did not weaken the
search's network protections or change exact placement verification.
