"""Executed as nobody in Plane CE 1.5.1. No migrations, user sessions or direct SQL."""
import base64
import hashlib
import json
import os
import re
import sys
from types import SimpleNamespace
from uuid import UUID

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "plane.settings.production")
import django
from django.conf import settings
# This short-lived, unprivileged process has no access to the API container's log files.
settings.LOGGING_CONFIG = None
django.setup()

from crum import impersonate
from django.db import transaction
from django.db.models import Q
from plane.api.middleware.api_authentication import APIKeyAuthentication
from plane.app.permissions.page import ProjectPagePermission
from plane.app.serializers.page import PageSerializer
from plane.db.models import APIToken, Project, Page, ProjectPage, WorkspaceMember
from plane.utils.content_validator import validate_html_content

DENIED = {"status": "not_found_or_denied"}


def details(p):
    return dict(id=str(p.id), name=p.name, access=p.access, external_source=p.external_source,
                external_id=p.external_id, parent_id=str(p.parent_id) if p.parent_id else None,
                updated_at=p.updated_at.isoformat())


def canonical(value):
    # The editor may allocate random node IDs for otherwise identical content.
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items() if k not in ("id", "data-id")}
    if isinstance(value, list):
        return [canonical(v) for v in value]
    return value



from io import BytesIO
from html import escape
from html.parser import HTMLParser
from uuid import uuid4
from plane.db.models import FileAsset, PageVersion
from plane.settings.storage import S3Storage
from plane.app.serializers.page import PageBinaryUpdateSerializer

FILE = FileAsset.EntityTypeContext.PAGE_DESCRIPTION
SAVED = []
CONFLICT = {"status": "conflict", "written": False}


def version(p):
    raw = "\0".join([p.name, p.description_html, p.updated_at.isoformat()])
    return hashlib.sha256(raw.encode()).hexdigest()


def assets(p, pid):
    return FileAsset.objects.filter(workspace_id=WORKSPACE, project_id=pid, page=p,
                                    entity_type=FILE, is_uploaded=True, is_deleted=False)


def file_info(f):
    return {"attachment_id": str(f.id), "filename": f.attributes.get("name"), "size": int(f.size),
            "sha256": f.external_id if f.external_source == "project-os-sha256" else None,
            "url": BASE + f.asset_url}


def download(f):
    storage = S3Storage()
    res = storage.s3_client.get_object(Bucket=storage.aws_storage_bucket_name, Key=f.asset.name)
    data = res["Body"].read(5242881)
    if len(data) > 5242880:
        raise ValueError("file size")
    return data


def snapshot(p, pid):
    files = [file_info(f) for f in assets(p, pid)]
    return dict(**details(p), description_html=p.description_html, version=version(p),
                attachments=files, editor_binary=bool(p.description_binary),
                **page_text_fields(p.description_html, [f["url"] for f in files], include_text=True))


def retain(p, user):
    # Native version remains usable by Plane. The separate MCP journal keeps the full evidence.
    prev = PageVersion.objects.filter(page=p).order_by("-created_at").first()
    if prev and prev.description_html == p.description_html and prev.description_binary == p.description_binary:
        return str(prev.id)
    v = PageVersion.objects.create(page=p, workspace=p.workspace, owned_by=user,
                                   description_binary=p.description_binary, description_json=p.description_json,
                                   description_html=p.description_html)
    return str(v.id)


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.urls = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in ("href", "src") and v:
                self.urls.add(v.rstrip("/"))


def render_or_save(payload, p, user, pid):
    a = payload["args"]
    action = a["action"]
    if p.is_locked or ProjectPage.objects.filter(page=p).count() != 1:
        return {"status": "locked_or_shared", "written": False}
    if p.workspace_id != UUID(WORKSPACE) or p.archived_at:
        return DENIED
    if not a.get("change", {}).get("reason", "").strip():
        return {"status": "reason_required", "written": False}
    name = a.get("name", p.name)
    html = a.get("description_html", p.description_html)
    asset = None
    if action == "attach":
        if p.access != Page.PUBLIC_ACCESS:
            return {"status": "private_page", "reason": "Asset access is project-wide", "written": False}
        data = base64.b64decode(a["data_base64"], validate=True)
        filename = a["filename"]
        if not 0 < len(data) <= 5242880 or not re.fullmatch(r'[^/\\:\x00-\x1f"]{1,200}', filename):
            return DENIED
        digest = hashlib.sha256(data).hexdigest()
        old = assets(p, pid).filter(external_id=digest, external_source="project-os-sha256").first()
        if old and file_info(old)["url"].rstrip("/") in Links(p.description_html).urls:
            if download(old) != data:
                return {"status": "storage_mismatch", "verified": False}
            return dict(status="unchanged", verified=True, **snapshot(p, pid), attachment=file_info(old))
        asset = old or FileAsset(id=UUID(payload["asset_id"]) if not payload.get("prepare") else uuid4(),
                                workspace_id=WORKSPACE, project_id=pid, page=p, user=user,
                                entity_type=FILE, entity_identifier=str(p.id), size=len(data),
                                attributes=dict(name=filename, size=len(data), type=a["mime"]),
                                external_source="project-os-sha256", external_id=digest)
        href = file_info(asset)["url"]
        html = '<p><a href="' + href + '">' + escape(asset.attributes["name"]) + '</a></p>'
    if a.get("operation") and payload.get("prepare"):
        if not p.description_binary or len(p.description_html) + len(html) > 400000:
            return {"status": "unsupported_append", "written": False}
        return dict(status="ready", version=version(p), render=dict(
            base=base64.b64encode(p.description_binary).decode(), append=True, name=p.name,
            description_html=html, operation=a["operation"], heading=a["heading"], digest=a["digest"]))
    if version(p) != a["expected_version"]:
        return {**CONFLICT, "version": version(p)}
    if payload.get("prepare"):
        binary = base64.b64encode(p.description_binary or b"").decode()
        if asset and not binary:
            html = p.description_html + html
        return dict(status="ready", render=dict(base=binary, append=bool(binary and asset), name=name,
                                                description_html=html), asset_id=str(asset.id) if asset else None)
    fmt = payload["editor"]
    if a.get("operation") and canonical(fmt["json"]) == canonical(p.description_json):
        return {"status": "empty_append", "written": False}
    if not asset and name == p.name and canonical(fmt["json"]) == canonical(p.description_json):
        return dict(status="unchanged", verified=True, **snapshot(p, pid))
    update = PageBinaryUpdateSerializer(p, data=dict(description_html=fmt["html"],
                                      description_json=fmt["json"], description_binary=fmt["binary"]))
    if not update.is_valid():
        return validation_failure(update, "invalid_content")
    new_html = update.validated_data["description_html"]
    links = Links(new_html).urls
    if asset and href.rstrip("/") not in links:
        return {"status": "attachment_link_missing", "written": False}
    if not a.get("restore_revision"):
        for f in assets(p, pid):
            url = file_info(f)["url"].rstrip("/")
            if url in Links(p.description_html).urls and url not in links:
                return {"status": "would_drop_attachment", "written": False}
    before = snapshot(p, pid)
    retain(p, user)
    if asset and not old:
        obj = asset.asset.field.generate_filename(asset, filename)
        storage = S3Storage()
        SAVED.append(obj)
        if not storage.upload_file(BytesIO(data), obj, a["mime"], extra_args={"ContentDisposition": "attachment"}):
            raise ValueError("upload")
        asset.asset.name = obj
        asset.is_uploaded = True
        asset.save(force_insert=True)
        if download(asset) != data:
            raise ValueError("attachment mismatch")
    p.name = name
    update.save()
    p.refresh_from_db()
    if (p.name != name or p.description_html != new_html or p.description_json != fmt["json"]
            or bytes(p.description_binary) != base64.b64decode(fmt["binary"])):
        raise ValueError("verification failed")
    rev = retain(p, user)
    result = dict(status="uploaded" if asset else "updated", verified=True,
                  before=before, native_revision=rev, **snapshot(p, pid))
    if asset:
        result["attachment"] = file_info(asset)
    return result


def validation_failure(serializer, status):
    # Never return rejected field values or free-form serializer messages.
    fields = {}
    for key, errors in serializer.errors.items():
        if key in ("description_html", "description_binary", "description_json", "name", "access"):
            code = getattr(errors[0], "code", "") if isinstance(errors, list) and errors else ""
            fields[key] = code if code in {"max_length", "blank", "required", "null", "unique"} else "invalid"
    return {"status": status, "written": False, "stage": "plane_validation", "fields": fields,
            "reason": "Plane validation rejected " + (", ".join(fields) or "the page")}


def serve(payload):
    args = payload["args"]
    pid = str(UUID(args["project_id"]))
    action = args["action"]
    if action not in ("list", "retrieve", "create", "cleanup_test", "attach", "update", "read_file", "inventory", "lookup", "search", "brief"):
        return DENIED
    user, _ = APIKeyAuthentication().validate_api_token(payload["token"])
    if not APIToken.objects.filter(token=payload["token"], user=user).filter(
            Q(workspace_id=WORKSPACE) | Q(workspace_id__isnull=True)).exists():
        return DENIED
    if not WorkspaceMember.objects.filter(workspace_id=WORKSPACE, member=user, is_active=True).exists():
        return DENIED
    method = {"create": "POST", "cleanup_test": "DELETE", "update": "PATCH", "attach": "PATCH"}.get(action, "GET")
    request = SimpleNamespace(user=user, method=method)
    view = SimpleNamespace(kwargs=dict(slug=SLUG, project_id=pid))
    if action in ("retrieve", "cleanup_test", "attach", "update", "read_file"):
        view.kwargs["page_id"] = str(UUID(args["page_id"]))
    if not ProjectPagePermission().has_permission(request, view):
        return DENIED
    projects = Project.objects.filter(pk=pid, workspace_id=WORKSPACE, workspace__slug=SLUG,
                                      archived_at__isnull=True, page_view=True)
    if method != "GET":
        projects = projects.select_for_update()
    project = projects.first()
    if not project:
        return DENIED
    all_pages = Page.objects.filter(workspace_id=WORKSPACE, project_pages__project_id=pid,
                                    project_pages__deleted_at__isnull=True)
    visible = all_pages.filter(Q(owned_by=user) | Q(access=Page.PUBLIC_ACCESS), archived_at__isnull=True)
    if action == "lookup":
        matches = list(visible.filter(external_id=args["key"], external_source=args["external_source"])[:2])
        if len(matches) != 1:
            return {"status": "ambiguous" if matches else "not_found_or_denied"}
        view.kwargs["page_id"] = str(matches[0].id)
        if not ProjectPagePermission().has_permission(request, view):
            return DENIED
        return dict(status="ok", **snapshot(matches[0], pid))
    if action == "search":
        if args.get("cursor"):
            visible = visible.filter(id__gt=UUID(args["cursor"]))
        query = visible.order_by("id").defer("description_binary", "description_json", "description_stripped")
        ids = list(query.values_list("pk", flat=True)[:201])
        urls = {}
        for f in FileAsset.objects.filter(workspace_id=WORKSPACE, project_id=pid, page_id__in=ids,
                                         entity_type=FILE, is_uploaded=True, is_deleted=False):
            urls.setdefault(f.page_id, []).append(BASE + f.asset_url)
        return scan_text(query.filter(pk__in=ids).iterator(chunk_size=8), args, details, version, urls)
    if action == "brief":
        keys = ["vision", "roadmap", "rules", "queue", "limitations", "project-index", "current"]
        query = visible.filter(external_source="project-os-pages", external_id__in=keys)
        rows = list(query.defer("description_binary", "description_json")[:30])
        if len(rows) == 30:
            return {"status": "ambiguous"}
        return dict(status="ok", results=[dict(**details(x), version=version(x),
                    excerpt=brief_excerpt(x.description_html, x.external_id)) for x in rows])
    if action in ("list", "inventory"):
        size = min(100, max(1, int(args.get("per_page", 50))))
        if args.get("cursor"):
            visible = visible.filter(id__gt=UUID(args["cursor"]))
        query = visible.order_by("id").defer("description_binary", "description_json")
        if action == "list":
            query = query.defer("description_stripped")
        rows = list(query[:size+1])
        more = len(rows) > size
        if action == "inventory":
            entries = [dict(**details(x), version=version(x), links=sorted(Links(x.description_html).urls),
                            empty=not (x.description_stripped or "").strip()) for x in rows[:size]]
        else:
            urls = {}
            linked = [x.id for x in rows[:size] if "<pre" in (x.description_html or "").lower()]
            if linked:
                for f in FileAsset.objects.filter(workspace_id=WORKSPACE, project_id=pid, page_id__in=linked,
                                                  entity_type=FILE, is_uploaded=True, is_deleted=False):
                    urls.setdefault(f.page_id, []).append(BASE + f.asset_url)
            entries = [dict(**details(x), **page_text_fields(x.description_html, urls.get(x.id, ())))
                       for x in rows[:size]]
        return dict(status="ok", results=entries,
                    next_page_results=more, next_cursor=str(rows[size-1].id) if more else None)
    if action in ("retrieve", "attach", "read_file", "update"):
        query = visible if method == "GET" else visible.select_for_update()
        p = query.filter(pk=args["page_id"]).first()
        if not p:
            return DENIED
        if action == "retrieve":
            return dict(status="ok", **snapshot(p, pid))
        if action == "read_file":
            f = assets(p, pid).filter(pk=args["attachment_id"]).first()
            if not f or not f.is_project_accessible_to(user):
                return DENIED
            data = download(f)
            digest = hashlib.sha256(data).hexdigest()
            if file_info(f)["sha256"] not in (None, digest):
                return {"status": "storage_mismatch"}
            return dict(status="ok", **file_info(f), verified=True, data_base64=base64.b64encode(data).decode())
        with impersonate(user):
            return render_or_save(payload, p, user, pid)
    with impersonate(user):
        if action == "cleanup_test":
            # Private fixture teardown only, never exposed in the MCP catalog.
            key = args["external_id"]
            if pid != SANDBOX or project.identifier != "MCPTEST" or not re.fullmatch(r"[0-9a-f]{32}", key):
                return DENIED
            if args.get("fixture") == "queue":
                p = visible.filter(pk=args["page_id"], owned_by=user, external_source="project-os-pages",
                                   external_id="queue", name="MCPTEST queue " + key).first()
            elif args.get("fixture") == "import":
                p = visible.filter(pk=args["page_id"], owned_by=user, external_source="project-os-pages",
                                   external_id="source/" + key, name="MCPTEST import & " + key).first()
            else:
                p = visible.filter(pk=args["page_id"], owned_by=user, external_source="live-check",
                                   external_id=key, name="MCPTEST R&D " + key).first()
            if not p or Page.objects.filter(parent=p).exists() or ProjectPage.objects.filter(page=p).count() != 1:
                return DENIED
            for f in assets(p, pid):
                if f.external_source != "project-os-sha256":
                    return DENIED
                if not S3Storage().delete_files([f.asset.name]):
                    raise ValueError("storage cleanup")
                f.delete()
            PageVersion.objects.filter(page=p).delete()
            p.delete()
            return {"status": "clean" if not visible.filter(pk=args["page_id"]).exists() else "failed"}

        fmt = payload["editor"]
        valid, _, sanitized = validate_html_content(fmt["html"])
        if not valid:
            return {"status": "invalid_html", "written": False, "stage": "plane_validation",
                    "reason": "Plane rejected the HTML after conversion. Check tags, links and attributes."}
        html = sanitized if sanitized is not None else fmt["html"]
        binary = base64.b64decode(fmt["binary"], validate=True)
        key = dict(external_source=args["external_source"], external_id=args["external_id"])
        same = list(all_pages.filter(**key)[:2])
        access = args.get("access", 0)
        if same:
            p = same[0]
            if (len(same) != 1 or p.archived_at or p.owned_by_id != user.id or p.access != access
                    or p.name != args["name"] or canonical(p.description_json) != canonical(fmt["json"])
                    or not p.description_binary):
                return {"status": "conflict", "written": False}
            return dict(status="unchanged", verified=True, **snapshot(p, pid))
        if visible.filter(name__iexact=args["name"]).exists():
            return {"status": "conflict", "written": False}
        serializer = PageSerializer(data={"name": args["name"], "access": access}, context={
            "project_id": project.id, "owned_by_id": user.id, "description_html": html,
            "description_json": fmt["json"], "description_binary": binary})
        if not serializer.is_valid():
            return validation_failure(serializer, "invalid")
        p = serializer.save(**key)
        fresh = visible.get(pk=p.pk, **key)
        if (fresh.name != args["name"] or fresh.description_html != html or fresh.access != access
                or bytes(fresh.description_binary) != binary or fresh.description_json != fmt["json"]):
            raise ValueError("verification failed")
        return dict(status="created", verified=True, native_revision=retain(fresh, user), **snapshot(fresh, pid))


payload = json.load(sys.stdin)
SLUG = payload["config"]["slug"]
WORKSPACE = payload["config"]["workspace_id"]
SANDBOX = payload["config"]["sandbox_id"]
BASE = payload["config"]["base_url"]
try:
    with transaction.atomic():
        result = serve(payload)
except Exception as exc:
    if SAVED:
        S3Storage().delete_files(SAVED)
    result = {"status": "error", "kind": type(exc).__name__}
print(json.dumps({**result, "project_id": payload["args"]["project_id"]}))
