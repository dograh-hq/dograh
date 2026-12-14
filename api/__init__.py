"""Allow an installed Enterprise wheel to contribute the api.ee subpackage."""

from pkgutil import extend_path

# Keep the checkout (or mounted edition) first, then search installed packages.
__path__ = extend_path(__path__, __name__)
