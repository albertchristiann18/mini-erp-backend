from django.db.models.fields.files import FieldFile
from django.http import FileResponse, Http404


def local_file_response(
    file: FieldFile, *, as_attachment: bool, content_type: str | None = None
) -> FileResponse:
    if not file:
        raise Http404
    try:
        file.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc

    return FileResponse(
        file,
        as_attachment=as_attachment,
        content_type=content_type,
        headers={"Cache-Control": "private, no-store", "Content-Security-Policy": "sandbox"},
    )
