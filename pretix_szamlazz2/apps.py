from django.utils.timezone import now
from django.utils.translation import gettext_lazy

from . import __version__

try:
    from pretix.base.plugins import PluginConfig
except ImportError:
    raise RuntimeError("Please use pretix 2.7 or above to run this plugin!")


class PluginApp(PluginConfig):
    default = True
    name = "pretix_szamlazz2"
    verbose_name = "Számlázz.hu"

    class PretixPluginMeta:
        name = gettext_lazy("Számlázz.hu invoices")
        author = "Patrick Chilton"
        description = gettext_lazy("Issues invoices and storno invoices on szamlazz.hu for paid, cancelled and "
                                   "changed orders, and shows them on the order page.")
        visible = True
        version = __version__
        category = "INTEGRATION"
        compatibility = "pretix>=2026.4.0"
        settings_links = [
            ((gettext_lazy("Settings"), "Számlázz.hu"), "plugins:pretix_szamlazz2:settings", {}),
        ]

    def ready(self):
        from . import signals  # NOQA

    def installed(self, event):
        # Orders placed before this are left alone; see invoicing.not_handled. Kept from the first time the
        # plugin is enabled, so turning it off and on again doesn't drop orders it already looks after.
        from .invoicing import SINCE_SETTING

        if not event.settings.get(SINCE_SETTING):
            event.settings.set(SINCE_SETTING, now())
