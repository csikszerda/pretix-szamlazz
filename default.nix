{ lib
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

  pythonImportsCheck = [
    "pretix_szamlazz"
    "pretix_szamlazz2"
  ];
}
