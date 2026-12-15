import importlib.util, tempfile, pathlib, json, hashlib, unittest
spec=importlib.util.spec_from_file_location('runner','scripts/mcp-replay-host.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class RetryTest(unittest.TestCase):
 def test_explicit_retry_preserves_original_and_executes_once(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=pathlib.Path(tmp);data=root/'data';q=data/'mcp-replay-requests';q.mkdir(parents=True)
   b=data/'runtime-evidence/ready/production/test';b.mkdir(parents=True);payload=b'{"userName":"root"}';sha=hashlib.sha256(payload).hexdigest()
   (b/'runtime-evidence.json').write_bytes(payload);(b/'.complete').write_text('test');(b/'manifest.json').write_text(json.dumps({'artifactId':'test','deploymentId':'production','payload':{'sha256':sha,'bytes':len(payload)}}))
   old={'schemaVersion':1,'id':'a'*64,'evidence':str((b/'runtime-evidence.json').relative_to(data)),'artifactId':'test','deploymentId':'production','payloadSha256':sha}
   (q/(old['id']+'.consumed')).write_text(json.dumps(old));failed=json.dumps({'exitCode':1,'message':'original failure','logRequestId':old['id']})
   (q/(old['id']+'.result')).write_text(failed);(q/(old['id']+'.log')).write_text('original log')
   scripts=root/'scripts';scripts.mkdir();(scripts/'runtime-feedback-replay.sh').write_text('if [ "$1" = --preflight ]; then exit 0; fi\ntest "$RUNTIME_FEEDBACK_NOTIFY" = false || exit 9\nmkdir -p "$HOME/data/runtime-feedback/completed/production"\necho "{}" > "$HOME/data/runtime-feedback/completed/production/test.json"\necho run >> "$HOME/calls"\n')
   # Untrusted request cannot opt out of pair deduplication.
   bad=dict(old,id='b'*64,retryOf=old['id']);(q/(bad['id']+'.request')).write_text(json.dumps(bad));m.run(root)
   self.assertEqual(json.loads((q/(bad['id']+'.result')).read_text())['exitCode'],1);self.assertFalse((root/'calls').exists())
   with self.assertRaises(ValueError):m.enqueue_retry(root,old['id'],'b'*64,'Existing shared id cannot become operator attempt')
   m.enqueue_retry(root,old['id'],'c'*64,'Operator explicitly authorized cached exact-image retry')
   with self.assertRaises(ValueError):m.enqueue_retry(root,old['id'],'c'*64,'Different request cannot reuse same authorization')
   m.run(root);self.assertEqual(json.loads((q/('c'*64+'.result')).read_text())['exitCode'],0)
   m.enqueue_retry(root,old['id'],'c'*64,'Operator explicitly authorized cached exact-image retry');m.run(root)
   self.assertEqual((root/'calls').read_text(),'run\n');self.assertEqual((q/(old['id']+'.result')).read_text(),failed);self.assertEqual((q/(old['id']+'.log')).read_text(),'original log')
   regular=dict(old,id='d'*64);(q/(regular['id']+'.request')).write_text(json.dumps(regular));m.run(root)
   self.assertEqual(json.loads((q/(regular['id']+'.result')).read_text())['exitCode'],0);self.assertEqual((root/'calls').read_text(),'run\n')
   with self.assertRaises(ValueError):m.enqueue_retry(root,'c'*64,'e'*64,'Cannot retry successful attempt')

if __name__=='__main__':unittest.main()
