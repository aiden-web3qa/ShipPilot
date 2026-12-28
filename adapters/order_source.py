"""Order source adapter: never derive ownership from a shipping barcode."""

from uuid import UUID, uuid5

from core.common import digest, require, validate


def internal_id(tenant, platform, shop, external):
    # Stable key for integrations without their own preassigned order_id.
    return str(
        uuid5(UUID("805eb75e-0557-4b14-a91f-c753af29d89b"), digest([tenant, platform, shop, external]))
    )


def prepare(body):
    validate("OrderEvent", body)
    packages = set()
    lines = set()
    for pkg in body["packages"]:
        validate("Package", pkg)
        name = pkg["package_id"]
        require(name not in packages, 422, "DUPLICATE_PACKAGE")
        packages.add(name)
        for row in pkg["lines"]:
            validate("OrderLine", row)
            line = row["package_line_id"]
            require(line not in lines, 422, "DUPLICATE_LINE")
            require(type(row["quantity"]) is int and row["quantity"] <= 2147483647, 422, "BAD_QUANTITY")
            lines.add(line)
    require(type(body["source_version"]) is int, 422, "BAD_VERSION")
    return packages, lines
