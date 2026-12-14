{ lib
, python
, buildPythonPackage
, pretix-plugin-build
, setuptools
, xsdata
, requests
, pretix
, pytestCheckHook
, pytest-django
, lxml
, django-stubs
, pyrefly
}:

buildPythonPackage rec {
  pname = "pretix-szamlazz";
  version = "2.0.0";
  pyproject = true;

  # Only the plugin's own files, so scratch scripts in the checkout never end up in the package.
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.difference
      (lib.fileset.unions [
        ./pretix_szamlazz
        ./pretix_szamlazz2
        ./tests
        ./xsd
        ./pyproject.toml
        ./setup.py
        ./setup.cfg
        ./MANIFEST.in
        ./LICENSE
        ./README.rst
      ])
      (lib.fileset.fileFilter (file: file.hasExt "pyc" || file.hasExt "mo") ./.);
  };

  build-system = [
    pretix-plugin-build
    setuptools
  ];

  dependencies = [
    xsdata
    requests
  ];

  nativeCheckInputs = [
    pretix
    pytestCheckHook
    pytest-django
    lxml
    django-stubs
    pyrefly
  ];

  preCheck = ''
    export HOME=$(mktemp -d)
    pyrefly check --python-interpreter-path "$(command -v python3)"
  '';

  # The tests import the plugin from the source tree, so they can't tell whether the package itself has
  # the templates and translations. Check that here.
  postInstall = ''
    for f in \
      templates/pretix_szamlazz2/settings.html \
      templates/pretix_szamlazz2/order_info.html \
      templates/pretix_szamlazz2/documents.html \
      templates/pretix_szamlazz2/_doc_state.html \
      locale/hu/LC_MESSAGES/django.mo \
      static/pretix_szamlazz2/hu-tax-number.js
    do
      test -e "$out/${python.sitePackages}/pretix_szamlazz2/$f" || { echo "missing from the package: pretix_szamlazz2/$f"; exit 1; }
    done
  '';

  pythonImportsCheck = [
    "pretix_szamlazz"
    "pretix_szamlazz2"
  ];
}
