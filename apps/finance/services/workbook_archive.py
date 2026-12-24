from io import BytesIO
from zipfile import ZipFile


class WorkbookArchiveError(ValueError):
    pass


def read_workbook_archive(path: str, max_upload: int, max_expanded: int) -> bytes:
    with open(path, "rb") as file:
        data = file.read(max_upload + 1)
    if len(data) > max_upload:
        raise WorkbookArchiveError("compressed")
    with ZipFile(BytesIO(data)) as archive:
        members = archive.infolist()
        if sum(member.file_size for member in members) > max_expanded:
            raise WorkbookArchiveError("expanded")
        if any(member.flag_bits & 1 for member in members):
            raise WorkbookArchiveError("encrypted")
    return data
