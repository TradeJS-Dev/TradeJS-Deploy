#!/usr/bin/env python3
"""Remove only planned images and expired replay leases; never prune volumes."""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_files import BrokerFiles


REPOSITORIES = {
    'APP_IMAGE_TAG': 'ghcr.io/tradejs-dev/tradejs-project-app',
    'AGENT_IMAGE_TAG': 'ghcr.io/tradejs-dev/tradejs-agent',
    'ML_INFER_IMAGE_TAG': 'ghcr.io/tradejs-dev/tradejs-ml-infer',
    'SITE_IMAGE_TAG': 'ghcr.io/tradejs-dev/tradejs-site',
    'DOCS_IMAGE_TAG': 'ghcr.io/tradejs-dev/tradejs-docs',
}
LEASE = 'tradejs.runtime-feedback.image-lease'
EXPIRES = 'tradejs.runtime-feedback.expires-at'


def docker(*args, capture_error=False):
    stderr = subprocess.PIPE if capture_error else None
    return subprocess.check_output(['docker', *args], text=True, stderr=stderr).strip()


def inventory(kind):
    for attempt in range(3):
        ids = sorted(set(docker(kind, 'ls', '-aq', '--no-trunc').split()))
        if not ids:
            return []
        try:
            objects = json.loads(docker(kind, 'inspect', *ids, capture_error=True))
        except subprocess.CalledProcessError as error:
            # A concurrent removal invalidates the entire batch, including partial stdout.
            errors = (error.stderr or '').strip().splitlines()
            if attempt == 2 or not errors or not all(
                    re.search(r'No such (?:container|image|object):', line) for line in errors):
                if errors:
                    print(error.stderr.strip(), file=sys.stderr)
                raise
            continue
        if sorted(obj['Id'] for obj in objects) != ids:
            raise ValueError(f'Incomplete Docker {kind} inventory; refusing cleanup')
        return objects


def release_snapshot(root):
    current = root / 'release.env'
    if not current.is_file():
        raise ValueError('release.env is required; refusing cleanup')
    return {
        name: (root / name).read_bytes() if (root / name).exists() else None
        for name in ('release.env', 'release.env.previous')
    }


def release_refs(snapshot):
    refs = set()
    for name, content in snapshot.items():
        if content is None:
            continue
        values = {}
        for line in content.decode().splitlines():
            key, separator, value = line.partition('=')
            if (not separator or key in values
                    or key not in {*REPOSITORIES, 'PROJECT_SHA'}
                    or not re.fullmatch('[0-9a-f]{40}', value)):
                raise ValueError(f'Invalid release state: {name}')
            values[key] = value
        if set(values) != {*REPOSITORIES, 'PROJECT_SHA'}:
            raise ValueError(f'Incomplete release state: {name}')
        refs.update(f'{repo}:{values[key]}' for key, repo in REPOSITORIES.items())
    return refs


def expired(container, now):
    labels = container['Config'].get('Labels') or {}
    expiry = labels.get(EXPIRES, '')
    return (labels.get(LEASE) == 'true'
            and container['State']['Status'] in ('created', 'exited')
            and not container['State']['Running']
            and re.fullmatch('[0-9]+', expiry) is not None
            and 0 < int(expiry) <= now)


def created_at(image):
    return datetime.datetime.fromisoformat(image['Created'].replace('Z', '+00:00')).timestamp()


def image_refs(image):
    return set(image.get('RepoTags') or []) | set(image.get('RepoDigests') or [])


def evidence_stamp(root):
    """Detect publication or replacement of retention inputs during cleanup."""
    result = []
    for subdir in ('runtime-evidence/ready', 'runtime-feedback/ready', 'runtime-feedback/completed'):
        directory = root / 'data' / subdir
        path = root
        for part in directory.relative_to(root).parts:
            path = path / part
            if path.is_symlink():
                raise ValueError('Symlink in runtime retention inputs')
        if not directory.exists():
            continue
        def fail(error):
            raise error
        for parent, directories, names in os.walk(directory, followlinks=False, onerror=fail):
            for name in directories + names:
                path = Path(parent) / name
                if path.is_symlink():
                    raise ValueError('Symlink in runtime retention inputs')
            for name in names:
                if name in ('.complete', 'manifest.json', 'runtime-evidence.json', 'replay-runtime-evidence.json') or subdir.endswith('/completed'):
                    path = Path(parent) / name
                    info = path.stat(follow_symlinks=False)
                    result.append((str(path), info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return sorted(result)


def verified_payload(files, bundle, descriptor, filename):
    if descriptor.get('file') != filename:
        raise ValueError('Unexpected runtime retention payload name')
    payload = files.read(bundle / filename, 256 * 1024 * 1024)
    if len(payload) != descriptor.get('bytes') or hashlib.sha256(payload).hexdigest() != descriptor.get('sha256'):
        raise ValueError('Runtime retention payload checksum mismatch')
    return payload


def replay_completed(files, root, deployment, artifact, checksum, runtime):
    """An unverified completion can only keep an image, never release one."""
    try:
        receipt = json.loads(files.read(root / 'data/runtime-feedback/completed' / deployment / (artifact + '.json'), 48_000))
        if receipt.get('runtimeEvidenceArtifactId') != artifact:
            return False
        bundle = Path(receipt['runtimeFeedbackBundle'])
        if not bundle.is_relative_to(root / 'data/runtime-feedback/ready'):
            return False
        manifest = json.loads(files.read(bundle / 'manifest.json', 48_000))
        if manifest.get('runtimeEvidence') != {'artifactId': artifact, 'payloadSha256': checksum}:
            return False
        if (manifest.get('deploymentId') != deployment or manifest.get('producer') != runtime['producer']
                or any(manifest.get('window', {}).get(k) != runtime['window'][k] for k in ('startTime', 'endTime'))):
            return False
        if files.read(bundle / '.complete', 1024).decode().strip() != manifest['artifactId']:
            return False
        verified_payload(files, bundle, manifest['payloads']['replayEvidence'], 'replay-runtime-evidence.json')
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def evidence_image_refs(root):
    """Protect pending bundles and the latest open trades of each composition."""
    required, latest, dependencies = set(), {}, []
    with BrokerFiles(root) as files:
        for marker in sorted((root / 'data/runtime-evidence/ready').glob('*/*/*/*/*/.complete')):
            bundle = marker.parent
            manifest = json.loads(files.read(bundle / 'manifest.json', 48_000))
            artifact = manifest['artifactId']
            deployment = manifest['deploymentId']
            if (not re.fullmatch(r'[A-Za-z0-9._-]{1,256}', artifact)
                    or not re.fullmatch(r'[A-Za-z0-9_-]+', deployment)
                    or bundle.name != artifact or marker.relative_to(root / 'data/runtime-evidence/ready').parts[0] != deployment
                    or files.read(marker, 1024).decode().strip() != artifact):
                raise ValueError('Runtime retention bundle binding mismatch')
            value = json.loads(verified_payload(files, bundle, manifest['payload'], 'runtime-evidence.json'))
            producer = value['producer']
            if not re.fullmatch(r'sha256:[a-f0-9]{64}', producer['imageDigest']) or not re.fullmatch(r'[a-f0-9]{40}', producer['projectSha']):
                raise ValueError('Invalid runtime retention producer')
            dep = value['deployment']
            if dep['id'] != deployment:
                raise ValueError('Runtime retention deployment mismatch')
            ref = REPOSITORIES['APP_IMAGE_TAG'] + '@' + producer['imageDigest']
            end = value['window']['endTime']
            if not isinstance(end, int) or end <= 0:
                raise ValueError('Invalid runtime retention window')
            key = (deployment, dep['accountId'], dep.get('deploymentCompositionId', producer['projectSha']))
            active = any(w['trade'].get('status') != 'closed' for w in value['runtime']['trades'])
            previous = latest.get(key)
            if previous is None or end > previous[0]:
                latest[key] = (end, {ref} if active else set())
            elif end == previous[0] and active:
                previous[1].add(ref)
            pending = not replay_completed(files, root, deployment, artifact, manifest['payload']['sha256'], value)
            if pending:
                required.add(ref)
            dependencies.append({'artifactId': artifact, 'image': ref, 'pendingReplay': pending,
                                 'openTrades': active, 'endTime': end})
    for _, refs in latest.values():
        required.update(refs)
    return required, dependencies


def plan(images, containers, snapshot, now, min_age, evidence_refs=()):
    required = release_refs(snapshot)
    local_tags = {tag: image['Id'] for image in images for tag in image.get('RepoTags') or []}
    missing = required - local_tags.keys()
    if missing:
        raise ValueError('Release images missing locally; refusing cleanup: ' + ', '.join(sorted(missing)))
    leases = [c for c in containers if expired(c, now)]
    removed = {c['Id'] for c in leases}
    keep = {c['Image'] for c in containers if c['Id'] not in removed}
    keep.update(local_tags[tag] for tag in required)
    keep.update(image['Id'] for image in images if image_refs(image) & set(evidence_refs))
    # In addition to declared releases, retain two newest immutable images per component.
    for repo in REPOSITORIES.values():
        versions = [image for image in images if any(
            re.fullmatch(re.escape(repo) + ':[0-9a-f]{40}', tag)
            for tag in image.get('RepoTags') or [])]
        keep.update(image['Id'] for image in sorted(versions, key=created_at, reverse=True)[:2])
    candidates = []
    for image in images:
        tags = image.get('RepoTags') or []
        managed = all(tag.rsplit(':', 1)[0] in REPOSITORIES.values() for tag in tags)
        if image['Id'] not in keep and managed and now - created_at(image) >= min_age:
            candidates.append(image)
    return leases, candidates, keep


def apply(root, snapshot, leases, images, keep, evidence_state=None):
    def check_release():
        if release_snapshot(root) != snapshot:
            raise ValueError('Release state changed during cleanup; stopping')

    def check_evidence():
        if evidence_state is None:
            return evidence_image_refs(root)[0]
        refs, stamp = evidence_state
        if evidence_stamp(root) != stamp:
            raise ValueError('Runtime retention inputs changed during cleanup; stopping')
        return refs

    for lease in leases:
        check_release()
        check_evidence()
        current = json.loads(docker('container', 'inspect', lease['Id']))[0]
        if expired(current, time.time()):
            # No force and no -v: running containers and their volumes cannot be removed.
            docker('container', 'rm', lease['Id'])
            print('Removed expired lease:', lease['Id'], flush=True)
    for image in images:
        check_release()
        if image_refs(image) & check_evidence():
            continue
        image_id = image['Id']
        if image_id in keep or docker('container', 'ls', '-aq', '--filter', f'ancestor={image_id}'):
            continue
        current = json.loads(docker('image', 'inspect', image_id))[0]
        if (sorted(current.get('RepoTags') or []) != sorted(image.get('RepoTags') or [])
                or sorted(current.get('RepoDigests') or []) != sorted(image.get('RepoDigests') or [])):
            raise ValueError('Image references changed during cleanup; stopping')
        refs = current.get('RepoTags') or [image_id]
        for ref in refs:
            if json.loads(docker('image', 'inspect', ref))[0]['Id'] != image_id:
                raise ValueError('Image tag changed during cleanup; stopping')
        # Docker also refuses removal if a container acquired the image meanwhile.
        docker('image', 'rm', *refs)
        print('Removed image:', image_id, flush=True)


def available_bytes(root):
    stat = os.statvfs(root)
    return stat.f_bavail * stat.f_frsize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--release-dir', type=Path, default=Path.home())
    args = parser.parse_args()
    root = args.release_dir.resolve()
    with (root / '.docker-image-maintenance.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshot = release_snapshot(root)
        stamp = evidence_stamp(root)
        required_evidence, dependencies = evidence_image_refs(root)
        if evidence_stamp(root) != stamp:
            raise ValueError('Runtime retention inputs changed during planning; stopping')
        before_containers = inventory('container')
        all_images = inventory('image')
        leases, images, keep = plan(all_images, before_containers, snapshot, time.time(), 86400, required_evidence)
        local_refs = set().union(*(image_refs(image) for image in all_images))
        print(json.dumps({'dryRun': args.dry_run, 'expiredContainers': [c['Id'] for c in leases],
                          'deleteImages': [{'id': i['Id'], 'tags': i.get('RepoTags')} for i in images],
                          'preserveImages': sorted(keep), 'evidenceImageRefs': sorted(required_evidence),
                          'missingEvidenceImages': sorted(required_evidence - local_refs),
                          'evidenceBundlesChecked': len(dependencies)}, indent=2), flush=True)
        if args.dry_run:
            return
        before = available_bytes(root)
        apply(root, snapshot, leases, images, keep, (required_evidence, stamp))
        after_containers = {c['Id']: c for c in inventory('container')}
        for old in before_containers:
            if not old['State']['Running']:
                continue
            current = after_containers.get(old['Id'])
            if (current is None or not current['State']['Running']
                    or current['Image'] != old['Image']
                    or current['State']['StartedAt'] != old['State']['StartedAt']
                    or current['RestartCount'] != old['RestartCount']
                    or (old['State'].get('Health', {}).get('Status') == 'healthy'
                        and current['State'].get('Health', {}).get('Status') != 'healthy')):
                raise ValueError('Running container changed or became unhealthy: ' + old['Name'])
        remaining = {image['Id'] for image in inventory('image')}
        if not keep <= remaining:
            raise ValueError('A protected image is missing after cleanup')
        print(json.dumps({'freedBytes': available_bytes(root) - before,
                          'availableBytes': available_bytes(root),
                          'runningContainersVerified': True}))


if __name__ == '__main__':
    main()
