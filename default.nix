{ lib
, buildPythonPackage
, fetchFromGitHub
, pretix-plugin-build
, setuptools
, xsdata
, requests
}:

buildPythonPackage rec {
  pname = "pretix-szamlazz";
  version = "1.0.0";
  pyproject = true;

  src = ./.;

  build-system = [
    pretix-plugin-build
    setuptools
  ];

  dependencies = [
    xsdata
    requests
  ];

  doCheck = false; # no tests

  pythonImportsCheck = [
    "pretix_szamlazz"
  ];
}