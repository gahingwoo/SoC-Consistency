SUMMARY     = "SoC-Consistency — hardware constraint checker for Device Tree Sources"
HOMEPAGE    = "https://github.com/gahingwoo/SoC-Consistency"
LICENSE     = "MIT"
LIC_FILES_CHKSUM = "file://LICENSE;md5=406258da13926163919baa5a7c4cde6f"

# The version is in the file name.  For a new release rename the file and take the
# sha256 of the .tar.gz from https://pypi.org/project/soc-consistency/#files, or run
# scripts/update_recipe.py.
PYPI_PACKAGE = "soc_consistency"
SRC_URI[sha256sum] = "7848372a7c77eadb902bef17386add547efb39055d5ddfcccf09f70314cad9c9"

inherit pypi python_setuptools_build_meta

RDEPENDS:${PN} += "python3-click python3-pyyaml"
RDEPENDS:${PN}:append:class-target = " python3-modules"

# socc.bbclass runs it on the build host
BBCLASSEXTEND = "native"
