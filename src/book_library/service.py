from __future__ import annotations
import collections, copy, gzip, hashlib, json, os, re, sqlite3, stat as stat_mod, time, unicodedata
from pathlib import Path
from . import block_records, exact_index
from .storage import now, uid, stable, digest, read_json, atomic_json, writer, append_jsonl, jsonl, SCHEMA, connect
from .defaults import FOCUSES, TAXONOMY
from .install_defaults import default_library_root

FACETS = {'subjects','disciplines','themes','motifs','questions','forms','people','places','works','artworks','biblical_references','periods','cultures','traditions','media','approaches'}
STOP = set('a an the of for to in on with and or is are was were how what which who why when does do can about from by into as that this me find show passages passage book books discuss discussion'.split())
EXTRACT_VERSION = '3'
INDEX_VERSION = '8'  # Per-book incremental exact shards.
_COURSE_UNSET = object()


def norm(text):
    return ''.join(c for c in unicodedata.normalize('NFKD',str(text)).lower() if not unicodedata.combining(c))


def terms(text): return [t for t in re.findall(r'[^\W_]+',norm(text)) if t not in STOP]


def compact(value): return json.dumps(value,ensure_ascii=False,separators=(',',':'))


def catalog_signature(cat):
    return hashlib.sha256(compact({'files':[(f['id'],f['path'],f.get('sha256'),f.get('state'),f.get('available')) for f in cat['files'].values()],'works':cat['works']}).encode()).hexdigest()


def match_offset(text,needles):
    """Find search wording in normalized text, returning a source-character offset."""
    normalized=norm(text)
    positions=[normalized.find(norm(t)) for t in sorted(needles,key=len,reverse=True) if len(t)>2 and norm(t) in normalized]
    if positions:
        # Normalization can remove combining accents or expand ligatures. Map
        # its match offset back to source characters before slicing citation text.
        normalized_offset=0
        for source_offset,char in enumerate(text):
            normalized_offset+=len(norm(char))
            if normalized_offset>positions[0]:
                return source_offset
    return None


def excerpt_range(text,needles,limit=700):
    match=match_offset(text,needles)
    start=max(0,match-180) if match is not None else 0
    if start+limit>len(text): start=max(0,len(text)-limit)
    end=min(len(text),start+limit)
    return {'text':('…' if start else '')+text[start:end]+('…' if end<len(text) else ''),
            'excerpt_start':start,'excerpt_end':end}


def excerpt_near(text,needles,limit=700):
    return excerpt_range(text,needles,limit)['text']



def location(block, file):
    return block_records.format_block_location(
        file['path'], block.get('locator'), block.get('ordinal', 0), block.get('page')
    )


_VALID_PDF_TEXT_LAYER_STATUSES = frozenset({
    'present',
    'partial',
    'missing_needs_ocr',
    'empty',
    'ocr',
    'mixed_text_and_ocr',
})


def _valid_extraction_payload(extraction, path):
    if not isinstance(extraction, dict):
        return False
    if not isinstance(extraction.get('blocks'), list) or not isinstance(extraction.get('metadata'), dict):
        return False
    if Path(path).suffix.lower() == '.pdf':
        pdf_meta = extraction['metadata'].get('pdf')
        if not isinstance(pdf_meta, dict):
            return False
        if pdf_meta.get('text_layer_status') not in _VALID_PDF_TEXT_LAYER_STATUSES:
            return False
        if type(pdf_meta.get('needs_ocr')) is not bool:
            return False
        for key in ('page_count', 'pages_with_text', 'pages_needing_ocr'):
            val = pdf_meta.get(key)
            if type(val) is not int or val < 0:
                return False
        image_only = pdf_meta.get('image_only_pages')
        if not isinstance(image_only, list) or not all(type(p) is int and p >= 1 for p in image_only):
            return False
    return True


def _pdf_text_layer_summary(extraction):
    pdf_meta=(extraction.get('metadata') or {}).get('pdf') if isinstance(extraction,dict) else None
    if not isinstance(pdf_meta,dict):
        return None
    summary={
        'status': pdf_meta.get('text_layer_status','present'),
        'needs_ocr': bool(pdf_meta.get('needs_ocr')),
        'page_count': int(pdf_meta.get('page_count',0)),
        'pages_with_text': int(pdf_meta.get('pages_with_text',0)),
        'pages_with_native_text': int(pdf_meta.get('pages_with_native_text',pdf_meta.get('pages_with_text',0))),
        'pages_recognized_by_ocr': int(pdf_meta.get('pages_recognized_by_ocr',0)),
        'pages_needing_ocr': int(pdf_meta.get('pages_needing_ocr',0)),
        'image_only_pages': list(pdf_meta.get('image_only_pages',[]))[:100],
        'ocr_pages': list(pdf_meta.get('ocr_pages',[]))[:100],
        'has_page_labels_tree': bool(pdf_meta.get('has_page_labels_tree')),
    }
    if isinstance(pdf_meta.get('ocr'),dict):
        summary['ocr']=copy.deepcopy(pdf_meta['ocr'])
    return summary


def _pdf_ocr_retryable(source, pdf_info, ocr_available):
    if not ocr_available or Path(source).suffix.lower() != '.pdf':
        return False
    if not isinstance(pdf_info, dict) or not pdf_info.get('needs_ocr'):
        return False
    ocr_meta = pdf_info.get('ocr')
    if not isinstance(ocr_meta, dict):
        return True
    limits_hit = ocr_meta.get('limits_hit')
    has_platform_unavailable = isinstance(limits_hit, list) and 'platform_unavailable' in limits_hit
    return bool(
        ocr_meta.get('status') in (None, 'unavailable', 'failed')
        or ocr_meta.get('timed_out_pages')
        or ocr_meta.get('failed_pages')
        or has_platform_unavailable
        or bool(ocr_meta.get('unavailable_reason'))
    )


def _apply_extraction_state(file_record, cache_name, extraction):
    pdf_summary=_pdf_text_layer_summary(extraction)
    if pdf_summary is not None:
        file_record['pdf_text_layer']=pdf_summary
    else:
        file_record.pop('pdf_text_layer',None)
    if pdf_summary and pdf_summary['status']=='missing_needs_ocr':
        pages_needed=pdf_summary['pages_needing_ocr']
        total_pages=pdf_summary['page_count']
        ocr_meta=pdf_summary.get('ocr') or {}
        if ocr_meta.get('status')=='unavailable' and ocr_meta.get('unavailable_reason'):
            suffix=' '+str(ocr_meta['unavailable_reason'])
        elif ocr_meta.get('status') in ('no_text_recognized','completed'):
            suffix=' On-device OCR recognized no readable text on those pages.'
        else:
            suffix=''
        file_record.update(
            state='needs_ocr',
            cache=cache_name,
            error=(
                f"This PDF has no readable text layer ({pages_needed} of {total_pages} "
                f"{'page appears' if pages_needed==1 else 'pages appear'} to be image-only scans and require OCR)."
                +suffix
            ),
        )
    elif pdf_summary and pdf_summary['status']=='empty':
        file_record.update(
            state='failed',
            cache=cache_name,
            error='This PDF contains no extractable text layer (pages may be blank or vector outlines without embedded text).',
        )
    else:
        file_record.update(state='ready',cache=cache_name,error=None)


def _record_extracted_isbns(cat, file_record, extraction):
    from .review_assessments import extraction_metadata_isbns

    fid = file_record.get('id')
    if not isinstance(fid, str) or not fid:
        return
    cat.setdefault('extracted_isbns', {})[fid] = {
        'sha256': file_record.get('sha256') or '',
        'isbns': extraction_metadata_isbns(extraction),
    }


class Library:
    def __init__(self,root=None,*,free_space=None,ocr_backend=None):
        self.root=Path(root or os.environ.get('LIBRARY_ROOT') or default_library_root()).expanduser().resolve()
        self.state=self.root/'.library'
        self._free_space=free_space
        self._ocr_backend=ocr_backend

    def _ocr_available(self):
        from .pdf_ocr import ocr_availability
        return bool(ocr_availability(self._ocr_backend).get('available'))

    def _catalog(self): return read_json(self.state/'catalog.json',{'schema_version':1,'works':{},'files':{},'acquisitions':{},'updated_at':None})
    def _curation(self): return jsonl(self.state/'curation.jsonl')
    def _active(self): return read_json(self.state/'current.json',{})
    def _db(self):
        return exact_index.open_exact_db(self)

    def _initialize(self):
        from .public_config import initialize, is_existing_library
        existing = is_existing_library(self) or any((self.state/'focuses').glob('*.json'))
        initialize(self, locked=True)
        for d in ('extractions','ocr','generations','focuses','pilot'): (self.state/d).mkdir(parents=True,exist_ok=True)
        marker = self.state/'defaults-initialized.json'
        if not marker.exists():
            if not existing:
                if not (self.state/'taxonomy.json').exists(): atomic_json(self.state/'taxonomy.json',TAXONOMY)
                for f in FOCUSES:
                    p=self.state/'focuses'/(f['id']+'.json')
                    if not p.exists(): atomic_json(p,{**f,'books':[],'origin':'codex','status':'provisional'})
            atomic_json(marker, {'version': 1, 'existing_library': bool(existing), 'created_at': now()})

    def _inventory_entry(self,p,aliases,found):
        if p.suffix.lower() not in {'.docx','.epub','.pdf'}:
            return
        try:
            st=p.stat(follow_symlinks=False)
        except OSError:
            return
        if not stat_mod.S_ISREG(st.st_mode):
            return
        alias=aliases.get(str(p),{})
        if alias and (st.st_size,st.st_mtime_ns)==(alias.get('size'),alias.get('mtime_ns')) and [st.st_dev,st.st_ino,st.st_ctime_ns]==alias.get('signature'):
            canonical=Path(alias.get('canonical_path',''))
            try:
                original=canonical.stat(follow_symlinks=False)
            except OSError:
                original=None
            if original is not None and stat_mod.S_ISREG(original.st_mode):
                if (original.st_size,original.st_mtime_ns)==(alias.get('canonical_size'),alias.get('canonical_mtime_ns')) and [original.st_dev,original.st_ino,original.st_ctime_ns]==alias.get('canonical_signature'):
                    return
        found[str(p)]={'size':st.st_size,'mtime_ns':st.st_mtime_ns}

    def _inventory(self):
        # Never follow directory symlinks or treat derived state as source material.
        found={}
        aliases=read_json(self.state/'source-aliases.json',{})
        if not self.root.is_dir(): raise ValueError('Library root does not exist: '+str(self.root))
        def onerror(exc): raise exc
        for base,dirs,files in os.walk(self.root,followlinks=False,onerror=onerror):
            dirs[:]=[d for d in dirs if not d.startswith('.') and not (Path(base)/d).is_symlink()]
            for name in files:
                self._inventory_entry(Path(base)/name,aliases,found)
        return found

    def _inventory_for_paths(self,scope_paths):
        """Stat only explicitly scoped regular source files without scanning unrelated folders."""
        found={}
        aliases=read_json(self.state/'source-aliases.json',{})
        if not self.root.is_dir(): raise ValueError('Library root does not exist: '+str(self.root))
        for raw_path in sorted(scope_paths):
            p=Path(raw_path)
            if self.root not in p.parents:
                continue
            self._inventory_entry(p,aliases,found)
        return found

    def _bootstrap(self,cat,*,pending_bindings=None,scope_paths=None):
        before=compact(cat)
        from .ai_permissions import _MISSING as _SUP_MISSING, _read_json_nofollow
        sup_raw=_read_json_nofollow(self.state/'superseded-acquisitions.json',_SUP_MISSING,label='Superseded acquisitions')
        superseded_legacy_keys=set()
        if sup_raw is not _SUP_MISSING:
            if not isinstance(sup_raw,dict):
                raise ValueError('Superseded acquisitions record must be a JSON object.')
            for item in sup_raw.get('legacy_keys',[]):
                if isinstance(item,(list,tuple)) and len(item)==3:
                    superseded_legacy_keys.add((str(item[0]),str(item[1]),str(item[2])))
        source=read_json(self.root/'.catalog/library.json',{})
        books=source.get('books',[]) if isinstance(source,dict) else source
        if isinstance(books,dict): books=list(books.values())
        books=[b for b in books if isinstance(b,dict) and b.get('folder') and b.get('title')]
        def _catalog_entry_key(entry):
            prov=entry.get('provider') or ('bookshare' if entry.get('bookshare_id') is not None else 'local')
            pid=entry.get('provider_id',entry.get('bookshare_id'))
            pid_str=str(pid).strip() if pid is not None and not isinstance(pid,bool) else ''
            return (entry.get('folder'),str(prov or 'local'),pid_str)
        seen_catalog_keys={_catalog_entry_key(b) for b in books}
        for manifest_path in sorted((self.root/'.catalog').glob('*.json')):
            if manifest_path.name in ('library.json','verification.json'): continue
            raw=read_json(manifest_path,{})
            records=raw if isinstance(raw,list) else raw.get('books',[]) if isinstance(raw,dict) else []
            if isinstance(records,dict): records=list(records.values())
            if isinstance(raw,dict) and raw.get('title') and raw.get('files'): records=[raw]
            for b in records:
                if isinstance(b,dict) and not b.get('files') and isinstance(raw,dict):
                    b={**b,'files':[f for f in raw.get('files',[]) if b.get('bookshare_id') is not None and str(f.get('bookshare_id'))==str(b.get('bookshare_id'))]}
                if isinstance(b,dict) and b.get('folder') and b.get('title') and b.get('files'):
                    key=_catalog_entry_key(b)
                    if key not in seen_catalog_keys:
                        books.append({**b,'source_catalog':manifest_path.name}); seen_catalog_keys.add(key)
        if superseded_legacy_keys:
            filtered_legacy=[]
            for b in books:
                norm_folder=str(Path(b['folder']).expanduser().resolve())
                _,prov,pid_str=_catalog_entry_key(b)
                if (norm_folder,prov,pid_str) in superseded_legacy_keys:
                    continue
                filtered_legacy.append(b)
            books=filtered_legacy
        from .intake_registration import acquisition_books, acquisition_priority
        books.extend(acquisition_books(self))
        normalized_books=[]
        for raw_book in books:
            b={**raw_book,'folder':str(Path(raw_book['folder']).expanduser().resolve()),'files':[{**f,'path':str(Path(f['path']).expanduser().resolve())} for f in raw_book.get('files',[])]}
            if self.root not in Path(b['folder']).parents and Path(b['folder'])!=self.root: continue
            if any(self.root not in Path(f['path']).parents for f in b['files']): continue
            if scope_paths is not None and not any(f['path'] in scope_paths for f in b['files']):
                continue
            normalized_books.append(b)
        normalized_books.sort(key=acquisition_priority)
        newly_created_work_ids=set()
        for b in normalized_books:
            enriched={}
            manifest=b.get('source_catalog')
            if manifest:
                raw=read_json(self.root/'.catalog'/manifest,{})
                candidates=raw if isinstance(raw,list) else raw.get('books',[]) if isinstance(raw,dict) else []
                if isinstance(candidates,dict): candidates=list(candidates.values())
                for old in candidates:
                    if isinstance(old,dict) and (old.get('folder')==b.get('folder') or (b.get('bookshare_id') and str(old.get('bookshare_id'))==str(b['bookshare_id']))):
                        enriched.update(old); break
            enriched.update(b)
            existing=next((w for w in cat['works'].values() if (w.get('folder')==b.get('folder') or b.get('folder') in w.get('previous_folders',[]))),None)
            paths={f['path'] for f in b.get('files',[])}
            if existing is None:
                matches={f['work_id'] for f in cat['files'].values() if paths.intersection([f['path']]+f.get('previous_paths',[]))}
                if len(matches)==1: existing=cat['works'][matches.pop()]
            # A refreshed acquisition catalog may already contain a renamed folder. Verify
            # every destination's bytes before reconnecting it to missing historical files.
            rename_matches={}
            if existing is None and paths:
                possible={}
                for path in paths:
                    if not Path(path).is_file(): continue
                    sha=digest(path)
                    old=[f for f in cat['files'].values() if f.get('sha256')==sha and not Path(f['path']).exists()]
                    if len(old)==1: possible[path]=old[0]
                workids={f['work_id'] for f in possible.values()}
                if len(possible)==len(paths) and len(workids)==1:
                    existing=cat['works'][workids.pop()]; rename_matches=possible
            title=enriched['title']; author=enriched.get('author') or enriched.get('authors') or enriched.get('editors') or 'Unknown'
            if isinstance(author,list):
                from .citations import _display
                author=', '.join(_display(person) if isinstance(person,dict) else str(person) for person in author)
            canonical_intake=bool(b.get('_intake_acquisition_id'))
            edited=bool(enriched.get('editors')) or (not canonical_intake and bool(re.search(r'Anthology|Commentary|Feasting|Annotated|Study Bible|Quotations|Torah Queeries',title,re.I)))
            if author in ('Robert Alter','Willie James Jennings','Greg Carey'): edited=False
            if existing is None:
                workid=uid('work'); editionid=uid('edition')
                contributors=[] if author=='Unknown' or canonical_intake and not any(enriched.get(k) for k in ('authors','editors','translators')) else [{'id':uid('person'),'name':author,'role':'editor' if edited else 'author','origin':'catalog','status':'provisional'}]
                if canonical_intake:
                    from .citations import _display
                    contributors=[{'id':uid('person'),'name':_display(person) if isinstance(person,dict) else person,
                                   'role':role,'origin':'catalog','status':'provisional'}
                                  for key,role in (('authors','author'),('editors','editor'),('translators','translator'))
                                  for person in enriched.get(key,[]) or []]
                existing={'id':workid,'edition_id':editionid,'volume_id':uid('volume'),'title':title,'author':author,'contributors':contributors,'folder':b.get('folder'),'metadata':{},'profile':{},'metadata_pending':True,'created_at':now()}
                cat['works'][workid]=existing
                newly_created_work_ids.add(workid)
            workid=existing['id']; editionid=existing['edition_id']
            if not existing.get('metadata') or workid in newly_created_work_ids:
                existing.update(title=title,author=author)
                if canonical_intake:
                    from .citations import _display
                    existing['contributors']=[{'id':uid('person'),'name':_display(person) if isinstance(person,dict) else person,
                                               'role':role,'origin':'catalog','status':'provisional'}
                                              for key,role in (('authors','author'),('editors','editor'),('translators','translator'))
                                              for person in enriched.get(key,[]) or []]
                elif not existing.get('contributors') and author!='Unknown':
                    existing['contributors']=[{'id':uid('person'),'name':author,'role':'editor' if edited else 'author','origin':'catalog','status':'provisional'}]
            existing['metadata'].update({k:v for k,v in enriched.items() if k!='files' and not k.startswith('_')})
            if existing.get('folder')!=b.get('folder') and Path(b['folder']).is_dir():
                existing.setdefault('previous_folders',[]).append(existing.get('folder')); existing['folder']=b.get('folder')
            provider=b.get('_provider') or b.get('provider') or ('bookshare' if b.get('bookshare_id') is not None else 'local')
            provider_id=b.get('_provider_id',b.get('provider_id',b.get('bookshare_id')))
            acq_provenance=copy.deepcopy(b['_provenance']) if isinstance(b.get('_provenance'),dict) and b['_provenance'] else None
            acquisition=cat['acquisitions'].get(b.get('_intake_acquisition_id')) if canonical_intake else next((a for a in cat['acquisitions'].values() if a['work_id']==workid and a.get('provider')==provider and a.get('provider_id')==provider_id),None)
            if acquisition is None:
                aid=b.get('_intake_acquisition_id') or uid('acquisition'); acquisition={'id':aid,'work_id':workid,'edition_id':editionid,'provider':provider,'provider_id':provider_id,'record':enriched,'stage':'downloaded','created_at':now(),**({'provenance':acq_provenance} if acq_provenance else {})};cat['acquisitions'][aid]=acquisition
            else:
                if acquisition['record']!=enriched:
                    acquisition.setdefault('previous_records',[]).append(acquisition['record']); acquisition['record']=enriched
                if acq_provenance and acquisition.get('provenance')!=acq_provenance:
                    acquisition['provenance']=acq_provenance
            if pending_bindings is not None:
                pending_bindings.append((acquisition['id'], workid, acquisition))
            for order,metadata in enumerate(b.get('files',[])):
                path=metadata['path']
                file=next((f for f in cat['files'].values() if f['path']==path or path in f.get('previous_paths',[])),None) or rename_matches.get(path)
                if file is None:
                    fid=uid('file'); file={'id':fid,'work_id':workid,'edition_id':editionid,'path':path,'previous_paths':[],'versions':[],'available':False};cat['files'][fid]=file
                if file['path']!=path and Path(path).exists():
                    file['previous_paths'].append(file['path']);file['path']=path
                file.update(acquisition_id=acquisition['id'],sequence=metadata.get('sequence',order),catalog_metadata=metadata)
        return compact(cat)!=before

    _INTERNAL_CURATION_KEYS = frozenset({'work_record_decision', 'request_signature'})

    def _effective(self,cat):
        from .intake_curation import active_curation
        result=copy.deepcopy(cat['works']); slots={}
        for event in active_curation(self._curation()):
            public_event={k:v for k,v in event.items() if k not in self._INTERNAL_CURATION_KEYS}
            fields=public_event['value'].items() if public_event['field'] in ('profile','bibliography') else [(None,public_event['value'])]
            for subfield,value in fields:
                key=(public_event['target_id'],public_event['field'],subfield); old=slots.get(key)
                if old and old['origin']=='user' and public_event['origin']!='user': continue
                slots[key]={**public_event,'value':value}
        edits={}
        for (target,field,subfield),event in slots.items():
            if field in ('profile','bibliography'):
                combined=edits.setdefault((target,field),{**event,'value':{}})
                combined['value'][subfield]=event['value']
                combined.setdefault('field_events',{})[subfield]=event
            else: edits[(target,field)]=event
            if target in result:
                if field in ('profile','bibliography'):
                    result[target].setdefault(field,{})[subfield]=event['value']
                    if field=='profile':result[target]['metadata_pending']=False
                else: result[target][field]=event['value']
                result[target].setdefault('classifications',[]).append({**event,'profile_field':subfield})
        return result,edits

    def sync(self,path=None,rebuild=False,*,semantic=True):
        if path:
            hint=Path(path).expanduser().resolve()
            if hint!=self.root and self.root not in hint.parents: raise ValueError('sync --path must be inside the library.')
        if not self.root.is_dir(): raise ValueError('Library root does not exist: '+str(self.root))
        from .disk_guard import InsufficientDiskSpace, _local_candidate_id_safe, check_sync_space
        cfg=read_json(self.state/'config.json',{})
        settings=cfg.get('semantic',{}) if isinstance(cfg,dict) and isinstance(cfg.get('semantic'),dict) else {}
        if (
            semantic
            and settings.get('enabled') is True
            and settings.get('full_build_approved') is True
            and (settings.get('engine') in ('local','openai') or _local_candidate_id_safe(settings.get('engine')) is not None)
        ):
            check_sync_space(self,rebuild=rebuild,semantic=True)
        result=self._sync_exact(path,rebuild)
        if not semantic:
            return result
        from .ai_permissions import is_external_semantic_engine
        from .local_embeddings import build_local_only_index, restricted_local_settings
        from .public_config import is_semantic_approved, read_settings, validate_semantic_config
        from .semantic_library import _validate_engine
        config=read_settings(self.state)
        if 'semantic' in config and not isinstance(config['semantic'],dict):
            raise ValueError('Library semantic configuration must be a JSON object.')
        settings=validate_semantic_config(config.get('semantic',{}))
        primary_approved=is_semantic_approved(settings)
        primary_engine=None
        primary_engine_error=None
        if primary_approved:
            try:
                primary_engine=_validate_engine(settings.get('engine'))
            except ValueError as exc:
                primary_engine_error=str(exc)
                result['semantic']={'state':'pending','error':primary_engine_error,'exact_search_available':True}
        if primary_approved and primary_engine_error is None:
            try:
                from .semantic_library import build_index
                result['semantic']=build_index(self)
            except InsufficientDiskSpace as exc:
                if result.get('changed'):
                    from .disk_guard import reword_refusal
                    base_prefix=(
                        'Text search indexing finished and its exact index remains available, '
                        'but there is not enough free disk space to start the semantic index build'
                    )
                    if exc.details.get('preparation_artifacts_retained'):
                        prefix=base_prefix+' after the exact index changed.'
                        reassurance=(
                            exc.reassurance
                            or 'Preparation files from an interrupted attempt remain, '
                            'but no semantic snapshot, index, or paid requests were started.'
                        )
                    elif exc.details.get('lock_created'):
                        prefix=base_prefix+'.'
                        reassurance=(
                            exc.reassurance
                            or 'No semantic snapshot, index, cache preparation, or paid requests were started.'
                        )
                    elif exc.reassurance and not exc.reassurance.startswith('Nothing was written'):
                        prefix=base_prefix+'.'
                        reassurance=exc.reassurance
                    else:
                        prefix=base_prefix+'.'
                        reassurance='No semantic files were written, and no paid requests were started.'
                    raise reword_refusal(
                        exc,
                        prefix=prefix,
                        reassurance=reassurance,
                        exact_published=True,
                    ) from None
                raise
            except Exception as exc:
                result['semantic']={'state':'pending','error':str(exc) if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__,'exact_search_available':True}
        try:
            restricted_cfg=restricted_local_settings(self.state)
        except Exception as exc:
            result['restricted_local_semantic']={'state':'pending','error':str(exc) if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__,'exact_search_available':True}
            restricted_cfg={'enabled':False,'candidate_id':None}
        if restricted_cfg['enabled'] and restricted_cfg['candidate_id']:
            if primary_engine_error is not None:
                result['restricted_local_semantic']={'state':'pending','error':primary_engine_error,'exact_search_available':True}
            elif primary_engine is None or is_external_semantic_engine(primary_engine):
                try:
                    result['restricted_local_semantic']=build_local_only_index(self,restricted_cfg['candidate_id'],activate=False)
                except Exception as exc:
                    result['restricted_local_semantic']={'state':'pending','error':str(exc) if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__,'exact_search_available':True}
        return result

    def _sync_exact(self,path=None,rebuild=False,*,scope_paths=None):
        start=time.perf_counter()
        if path:
            hint=Path(path).expanduser().resolve()
            if hint!=self.root and self.root not in hint.parents: raise ValueError('sync --path must be inside the library.')
        if not self.root.is_dir(): raise ValueError('Library root does not exist: '+str(self.root))
        from contextlib import ExitStack
        from .ai_permissions import permission_write_guard, probe_work_dispatch_lock
        from .disk_guard import check_build_space, exact_build_needed
        if exact_build_needed(self,rebuild=rebuild):
            check_build_space(self,'exact')
        lock_created=not (self.state/'writer.lock').exists()
        locked_wids: list[str]=[]
        unlockable_wids: dict[str, Exception]={}
        while True:
            attempt_lock_wids=[wid for wid in locked_wids if wid not in unlockable_wids]
            with ExitStack() as stack:
                try:
                    stack.enter_context(permission_write_guard(self.state,attempt_lock_wids))
                except (OSError,ValueError) as lock_exc:
                    if len(attempt_lock_wids)==1:
                        unlockable_wids[attempt_lock_wids[0]]=lock_exc
                    else:
                        found_any=False
                        for wid in attempt_lock_wids:
                            probe_err=probe_work_dispatch_lock(self.state,wid)
                            if probe_err is not None:
                                unlockable_wids[wid]=probe_err
                                found_any=True
                        if not found_any:
                            for wid in attempt_lock_wids:
                                unlockable_wids[wid]=lock_exc
                    continue
                missing_or_result=self._sync_exact_under_locks(
                    path=path,
                    rebuild=rebuild,
                    start=start,
                    lock_created=lock_created,
                    locked_wids=attempt_lock_wids,
                    unlockable_wids=unlockable_wids,
                    scope_paths=scope_paths,
                )
            if isinstance(missing_or_result,list):
                locked_wids=sorted(set(locked_wids)|set(missing_or_result))
                continue
            return missing_or_result

    def _sync_exact_under_locks(self,*,path,rebuild,start,lock_created,locked_wids,unlockable_wids=None,scope_paths=None):
        from .disk_guard import InsufficientDiskSpace, check_build_space, exact_build_needed, reword_refusal
        with writer(self.state):
            checked_exact=False
            def _check_exact_space(*,post_init=False):
                try:
                    check_build_space(self,'exact')
                except InsufficientDiskSpace as exc:
                    if lock_created or post_init:
                        extra={'lock_created':True} if lock_created else {}
                        raise reword_refusal(
                            exc,
                            reassurance='No index files were written; your existing index and source books were not changed.',
                            **extra,
                        ) from None
                    raise
            if exact_build_needed(self,rebuild=rebuild):
                _check_exact_space()
                checked_exact=True
            def _work_file_fingerprints(catalog):
                by_work=collections.defaultdict(list)
                for item in catalog.get('files',{}).values():
                    wid=item.get('work_id')
                    if wid:
                        by_work[wid].append((
                            item.get('id'),
                            item.get('sequence'),
                            item.get('sha256'),
                            bool(item.get('available')),
                            item.get('state'),
                            item.get('extract_version'),
                        ))
                return {
                    wid:tuple(sorted(entries,key=lambda e:(e[1] if e[1] is not None else -1,str(e[0]))))
                    for wid,entries in by_work.items()
                }
            self._initialize(); cat=self._catalog()
            old_catalog_signature=catalog_signature(cat)
            old_file_fingerprints=_work_file_fingerprints(cat)
            old_work_records=copy.deepcopy(cat.get('works',{}))
            existing_work_ids=set(old_work_records)
            permission_warnings=[]
            scoped_set=({str(Path(p).expanduser().resolve()) for p in scope_paths}|{str(p) for p in scope_paths}) if scope_paths is not None else None
            pending_bindings=[]
            bootstrapped=self._bootstrap(cat,pending_bindings=pending_bindings,scope_paths=scoped_set)
            if pending_bindings:
                from .ai_permissions import (
                    _acquisitions_by_work,
                    _files_by_work,
                    _has_unreconciled_unreadable_acquisitions,
                    _read_store,
                    _work_permission_from_store,
                    bind_acquisition_to_work,
                    restrictive_bind_work_ids,
                )
                unlockable = unlockable_wids or {}
                store_load_err = None
                try:
                    perm_store = _read_store(self.state)
                except (OSError, ValueError) as exc:
                    perm_store = None
                    store_load_err = exc
                need_locks = (
                    restrictive_bind_work_ids(
                        self,
                        pending_bindings,
                        existing_work_ids=existing_work_ids,
                        store=perm_store,
                    )
                    if perm_store is not None
                    else []
                )
                missing=[wid for wid in need_locks if wid not in locked_wids and wid not in unlockable]
                if missing:
                    return missing
                acqs_by_work=_acquisitions_by_work(cat)
                files_by_work=_files_by_work(cat)
                unreadable_acqs=_has_unreconciled_unreadable_acquisitions(self.state,cat)
                need_locks_set=set(need_locks)
                blocked_unlockable=need_locks_set & set(unlockable)
                if blocked_unlockable:
                    for wid in sorted(blocked_unlockable):
                        # Only allow local exact indexing without this work's dispatch lock
                        # when external processing remains fail-closed blocked for the work.
                        still_blocked=(
                            perm_store is None
                            or _work_permission_from_store(
                                perm_store,
                                cat,
                                wid,
                                acquisitions_by_work=acqs_by_work,
                                files_by_work=files_by_work,
                                unreadable_acquisitions=unreadable_acqs,
                            )['is_local_only']
                        )
                        if not still_blocked:
                            raise unlockable[wid]
                for bind_aid,bind_wid,bind_acq in pending_bindings:
                    if bind_wid in blocked_unlockable:
                        lock_err=unlockable[bind_wid]
                        permission_warnings.append({
                            'kind': 'ai_permission_bind',
                            'work_id': bind_wid,
                            'acquisition_id': bind_aid,
                            'message': (
                                'Could not acquire the AI permission coordination lock for this acquisition '
                                'because permission lock state needs repair. Local exact indexing continued '
                                f'while external AI processing remains blocked ({type(lock_err).__name__}).'
                            ),
                        })
                        continue
                    if store_load_err is not None:
                        permission_warnings.append({
                            'kind': 'ai_permission_bind',
                            'work_id': bind_wid,
                            'acquisition_id': bind_aid,
                            'message': (
                                'Could not bind durable AI processing permission for this acquisition '
                                'because the permission store needs repair. External AI processing remains '
                                f'blocked until repaired ({type(store_load_err).__name__}).'
                            ),
                        })
                        continue
                    try:
                        if perm_store is None:
                            perm_store = _read_store(self.state)
                        bind_acquisition_to_work(
                            self,
                            bind_aid,
                            bind_wid,
                            acquisition_record=bind_acq,
                            catalog=cat,
                            acquisitions_by_work=acqs_by_work,
                            store=perm_store,
                            locked=True,
                            require_write_lock=bind_wid in existing_work_ids,
                        )
                    except (OSError,ValueError) as exc:
                        # A failed write may have replaced ai-permissions.json before failing;
                        # invalidate the cached view so the next bind reloads disk state.
                        perm_store = None
                        permission_warnings.append({
                            'kind': 'ai_permission_bind',
                            'work_id': bind_wid,
                            'acquisition_id': bind_aid,
                            'message': (
                                'Could not bind durable AI processing permission for this acquisition '
                                'because the permission store needs repair. External AI processing remains '
                                f'blocked until repaired ({type(exc).__name__}).'
                            ),
                        })
            inventory=self._inventory_for_paths(scoped_set) if scoped_set is not None else self._inventory()  # Complete scan must succeed before missing-file tombstones.
            bypath={f['path']:f for f in cat['files'].values()}
            missing=[f for f in cat['files'].values() if (scoped_set is None or f['path'] in scoped_set) and f['path'] not in inventory]
            if not checked_exact and (bootstrapped or any(f.get('available') for f in missing)):
                _check_exact_space(post_init=True)
                checked_exact=True
            changed=bootstrapped; extracted=0; errors=[]
            from .extract import extract_file
            import zlib
            ocr_available_cached=None
            def _ocr_retryable_for(src, pdf_info):
                nonlocal ocr_available_cached
                if Path(src).suffix.lower() != '.pdf' or not isinstance(pdf_info, dict) or not pdf_info.get('needs_ocr'):
                    return False
                if ocr_available_cached is None:
                    ocr_available_cached = self._ocr_available()
                return _pdf_ocr_retryable(src, pdf_info, ocr_available_cached)
            for source,stat in inventory.items():
                f=bypath.get(source)
                same_source=bool(f and f.get('size')==stat['size'] and f.get('mtime_ns')==stat['mtime_ns'] and f.get('sha256'))
                cache_present=bool(f and f.get('cache') and (self.state/'extractions'/f['cache']).is_file())
                ocr_retryable=_ocr_retryable_for(source,(f or {}).get('pdf_text_layer'))
                if same_source and cache_present and not ocr_retryable and f.get('state') in ('ready','needs_ocr') and f.get('extract_version')==EXTRACT_VERSION:
                    if not f.get('available'):
                        if not checked_exact:
                            _check_exact_space(post_init=True)
                            checked_exact=True
                        changed=True
                    f['available']=True; continue
                if not checked_exact:
                    _check_exact_space(post_init=True)
                    checked_exact=True
                sha=f['sha256'] if same_source else digest(source)
                if not f:
                    matches=[m for m in missing if m.get('sha256')==sha]
                    if len(matches)==1:
                        f=matches[0]; missing.remove(f); f['previous_paths'].append(f['path']); f['path']=source
                    else:
                        folder=str(Path(source).parent)
                        w=next((w for w in cat['works'].values() if w.get('folder')==folder),None)
                        if w is None:
                            candidates={x['work_id'] for x in cat['files'].values() if str(Path(x['path']).parent)==folder}
                            if len(candidates)==1:w=cat['works'][candidates.pop()]
                        if not w:
                            wid=uid('work'); w={'id':wid,'edition_id':uid('edition'),'volume_id':uid('volume'),'title':Path(source).stem,'author':'Unknown','contributors':[],'folder':folder,'metadata':{},'profile':{},'metadata_pending':True,'created_at':now()}; cat['works'][wid]=w
                        fid=uid('file'); f={'id':fid,'work_id':w['id'],'edition_id':w['edition_id'],'path':source,'previous_paths':[],'versions':[],'sequence':sum(x['work_id']==w['id'] for x in cat['files'].values()),'catalog_metadata':{}}
                        cat['files'][fid]=f
                changed=True; cache=self.state/'extractions'/(sha+'-v'+EXTRACT_VERSION+'.json.gz')
                f.update(stat,available=True,sha256=sha,extract_version=EXTRACT_VERSION)
                if not any(v['sha256']==sha for v in f['versions']): f['versions'].append({'sha256':sha,'size':stat['size'],'path':source,'seen_at':now()})
                try:
                    if not cache.exists() or ocr_retryable:
                        data=extract_file(Path(source),ocr_backend=self._ocr_backend,ocr_cache_dir=self.state/'ocr',pdf_sha256=sha); tmp=cache.with_suffix('.tmp')
                        with gzip.open(tmp,'wt',encoding='utf-8') as out: json.dump(data,out,ensure_ascii=False)
                        os.replace(tmp,cache); extracted+=1
                        _apply_extraction_state(f,cache.name,data)
                        _record_extracted_isbns(cat,f,data)
                        if f.get('state')=='failed':
                            errors.append({'path':source,'error':f['error']})
                    elif Path(source).suffix.lower()=='.pdf' or not f.get('state'):
                        try:
                            with gzip.open(cache,'rt',encoding='utf-8') as inp: data=json.load(inp)
                            if not _valid_extraction_payload(data, source):
                                raise ValueError('Invalid cached extraction payload.')
                            cached_pdf=(data.get('metadata') or {}).get('pdf') if isinstance(data,dict) else None
                            if _ocr_retryable_for(source,cached_pdf):
                                data=extract_file(Path(source),ocr_backend=self._ocr_backend,ocr_cache_dir=self.state/'ocr',pdf_sha256=sha); tmp=cache.with_suffix('.tmp')
                                with gzip.open(tmp,'wt',encoding='utf-8') as out: json.dump(data,out,ensure_ascii=False)
                                os.replace(tmp,cache); extracted+=1
                            _apply_extraction_state(f,cache.name,data)
                            _record_extracted_isbns(cat,f,data)
                        except (OSError,EOFError,ValueError,TypeError,KeyError,zlib.error):
                            data=extract_file(Path(source),ocr_backend=self._ocr_backend,ocr_cache_dir=self.state/'ocr',pdf_sha256=sha); tmp=cache.with_suffix('.tmp')
                            with gzip.open(tmp,'wt',encoding='utf-8') as out: json.dump(data,out,ensure_ascii=False)
                            os.replace(tmp,cache); extracted+=1
                            _apply_extraction_state(f,cache.name,data)
                            _record_extracted_isbns(cat,f,data)
                        if f.get('state')=='failed':
                            errors.append({'path':source,'error':f['error']})
                    else:
                        f.update(state='ready',cache=cache.name,error=None)
                except Exception as exc:
                    f.update(state='failed',error=f'{type(exc).__name__}: {exc}'); errors.append({'path':source,'error':f['error']})
            for f in missing:
                if f.get('available'): changed=True
                f['available']=False; f['state']='missing'
            for w in cat['works'].values():
                parents={str(Path(f['path']).parent) for f in cat['files'].values() if f['work_id']==w['id'] and f.get('available')}
                if len(parents)==1 and w.get('folder') not in parents:
                    new_folder=parents.pop();w.setdefault('previous_folders',[]).append(w.get('folder'));w['folder']=new_folder
            return self._publish_exact_generation_locked(
                cat,
                start=start,
                rebuild=rebuild,
                changed=changed,
                extracted=extracted,
                errors=errors,
                permission_warnings=permission_warnings,
                old_catalog_signature=old_catalog_signature,
                old_file_fingerprints=old_file_fingerprints,
                old_work_records=old_work_records,
                work_file_fingerprints_fn=_work_file_fingerprints,
                check_exact_space_fn=_check_exact_space,
                checked_exact=checked_exact,
            )

    def _refresh_work_exact_metadata_locked(self, cat, work_id, *, checked_exact=False):
        """Rebuild only work_id's exact shard under caller's writer lock after metadata backfill."""
        if work_id not in (cat.get('works') or {}):
            raise LookupError('Unknown book identifier.')
        from .disk_guard import check_build_space
        return self._publish_exact_generation_locked(
            cat,
            start=time.perf_counter(),
            rebuild=False,
            changed=True,
            extracted=0,
            errors=[],
            permission_warnings=[],
            old_catalog_signature=None,
            old_file_fingerprints={},
            old_work_records={},
            work_file_fingerprints_fn=lambda _c: {},
            check_exact_space_fn=lambda *, post_init=False: check_build_space(self, 'exact'),
            checked_exact=checked_exact,
            verify_source_hashes_on_repair=True,
        )

    def _publish_exact_generation_locked(
        self,
        cat,
        *,
        start,
        rebuild,
        changed,
        extracted,
        errors,
        permission_warnings,
        old_catalog_signature,
        old_file_fingerprints,
        old_work_records,
        work_file_fingerprints_fn,
        check_exact_space_fn,
        checked_exact,
        verify_source_hashes_on_repair=False,
    ):
            from .extract import extract_file
            from .scripture_refs import SCRIPTURE_INDEX_VERSION
            import zlib
            current=self._active()
            from .structure import ANALYZER_VERSION
            curation_hash=digest(self.state/'curation.jsonl') if (self.state/'curation.jsonl').exists() else ''
            source_signature=catalog_signature(cat)
            if not changed and not rebuild and current and current.get('format')==exact_index.GENERATION_FORMAT and current.get('index_version')==INDEX_VERSION and current.get('structure_version')==ANALYZER_VERSION and current.get('scripture_index_version')==SCRIPTURE_INDEX_VERSION and current.get('curation_hash')==curation_hash and current.get('source_signature')==source_signature and exact_index.active_shards_intact(self,current):
                from .semantic_library import refresh_acquisition_statuses
                if refresh_acquisition_statuses(self,cat):
                    atomic_json(self.state/'catalog.json',cat)
                from .storage_maintenance import maintain_exact_generations, maintain_structure_caches
                exact_retention=maintain_exact_generations(self)
                retention=maintain_structure_caches(self)
                return {'changed':False,'extracted':0,'generation':current['generation'],'seconds':round(time.perf_counter()-start,3),'errors':errors,'exact_retention':exact_retention,'structure_retention':retention,**({'warnings':permission_warnings} if permission_warnings else {})}
            if not checked_exact:
                check_exact_space_fn(post_init=True)
            cat['updated_at']=now()

            self._prepare_section_registry()
            works,edits=self._effective(cat)
            old_manifest=None
            reused_works={}
            to_build=[]
            old_work_ids=set()
            from contextlib import nullcontext
            with (self._db() if current else nullcontext()) as old_conn:
                if not rebuild and getattr(old_conn,'is_sharded',False):
                    old_manifest=old_conn.manifest
                if old_conn is not None:
                    if getattr(old_conn,'is_sharded',False):
                        old_work_ids=set(old_conn.work_order)
                    else:
                        old_work_ids={r[0] for r in old_conn.execute('SELECT id FROM works')}
                unreadable_edit_works=set()
                edits_by_work=exact_index.resolve_edit_owners(
                    self,old_conn,edits,cat,self._section_registry,
                    unreadable_works=unreadable_edit_works,
                )
                work_files={}
                work_sigs={}
                for workid,w in works.items():
                    files=sorted([f for f in cat['files'].values() if f['work_id']==workid],key=lambda f:(f['sequence'],f['path']))
                    work_files[workid]=files
                    work_sig=exact_index.compute_work_signature(
                        workid,w,files,edits_by_work.get(workid,()),self.state,
                        index_version=INDEX_VERSION,extract_version=EXTRACT_VERSION,
                        structure_version=ANALYZER_VERSION,block_format=block_records.BLOCK_FORMAT,
                        scripture_index_version=SCRIPTURE_INDEX_VERSION,
                    )
                    work_sigs[workid]=work_sig
                    old_entry=old_manifest['works'].get(workid) if old_manifest else None
                    if not rebuild and workid not in unreadable_edit_works and exact_index.can_reuse_shard(self,workid,old_entry,work_sig):
                        reused_works[workid]=old_entry
                    else:
                        to_build.append(workid)

                # Extraction caches are disposable. Before rebuilding affected works,
                # repair missing/corrupt derived data from its intact source without
                # reopening untouched books' caches.
                repaired_works=set()
                for workid in to_build:
                    for f in work_files[workid]:
                        if not f.get('available') or f.get('state') not in ('ready','needs_ocr') or not f.get('cache'): continue
                        cache=self.state/'extractions'/f['cache']
                        try:
                            with gzip.open(cache,'rt',encoding='utf-8') as inp: cached=json.load(inp)
                            if not _valid_extraction_payload(cached, f['path']):
                                raise ValueError('Invalid extraction cache structure')
                            if any(not isinstance(b,dict) or b.get('ordinal')!=i or not isinstance(b.get('kind'),str) or not isinstance(b.get('text'),str) or not isinstance(b.get('locator'),dict) for i,b in enumerate(cached['blocks'])):
                                raise ValueError('Invalid extraction cache block')
                        except (OSError,EOFError,ValueError,TypeError,zlib.error):
                            if verify_source_hashes_on_repair:
                                src_path=Path(f['path'])
                                try:
                                    src_st=src_path.lstat()
                                except OSError as exc:
                                    raise ValueError('Source file is missing or unreadable since indexing; run library sync before refreshing exact-index metadata.') from exc
                                if not stat_mod.S_ISREG(src_st.st_mode):
                                    raise ValueError('Source file must be an ordinary regular file; run library sync before refreshing exact-index metadata.')
                                expected_sha=f.get('sha256')
                                if not expected_sha or digest(src_path)!=expected_sha:
                                    raise ValueError('Source file bytes changed on disk since indexing; run library sync before refreshing exact-index metadata.')
                            try:
                                cached=extract_file(Path(f['path']),ocr_backend=self._ocr_backend,ocr_cache_dir=self.state/'ocr',pdf_sha256=f.get('sha256'));tmp=cache.with_suffix('.repair.tmp')
                                with gzip.open(tmp,'wt',encoding='utf-8') as out: json.dump(cached,out,ensure_ascii=False)
                                os.replace(tmp,cache);extracted+=1
                                _apply_extraction_state(f,cache.name,cached)
                                _record_extracted_isbns(cat,f,cached)
                                if f.get('state')=='failed':
                                    errors.append({'path':f['path'],'error':f['error']})
                            except Exception as exc:
                                f.update(state='failed',error=f'{type(exc).__name__}: {exc}')
                                errors.append({'path':f['path'],'error':f['error']})
                            repaired_works.add(workid)

                for workid in repaired_works:
                    work_sigs[workid]=exact_index.compute_work_signature(
                        workid,works[workid],work_files[workid],edits_by_work.get(workid,()),self.state,
                        index_version=INDEX_VERSION,extract_version=EXTRACT_VERSION,
                        structure_version=ANALYZER_VERSION,block_format=block_records.BLOCK_FORMAT,
                        scripture_index_version=SCRIPTURE_INDEX_VERSION,
                    )

                affected_old_work_ids=(set(to_build) & old_work_ids) | (old_work_ids - set(works))
                repairable_unchanged_works=set()
                if (
                    old_conn is not None
                    and getattr(old_conn,'is_sharded',False)
                    and isinstance(current,dict)
                    and old_catalog_signature==current.get('source_signature')
                    and curation_hash==current.get('curation_hash','')
                    and old_conn.manifest.get('index_version')==INDEX_VERSION
                    and old_conn.manifest.get('extract_version')==EXTRACT_VERSION
                    and old_conn.manifest.get('structure_version')==ANALYZER_VERSION
                    and old_conn.manifest.get('block_format')==block_records.BLOCK_FORMAT
                    and old_conn.manifest.get('scripture_index_version')==SCRIPTURE_INDEX_VERSION
                ):
                    new_file_fingerprints=work_file_fingerprints_fn(cat)
                    for wid in affected_old_work_ids:
                        if (
                            wid in works
                            and old_file_fingerprints.get(wid)==new_file_fingerprints.get(wid)
                            and old_work_records.get(wid)==cat.get('works',{}).get(wid)
                            and all(f.get('state')!='failed' for f in work_files.get(wid,()))
                        ):
                            repairable_unchanged_works.add(wid)
                if old_conn is not None and affected_old_work_ids:
                    from .passage_history import snapshot
                    snapshot(
                        self,
                        work_ids=affected_old_work_ids,
                        old_db=old_conn,
                        allow_unreadable_work_ids=repairable_unchanged_works,
                    )

            source_signature=catalog_signature(cat)
            atomic_json(self.state/'catalog.json',cat)
            gen_root=exact_index.generations_root(self)
            prev_gen=current.get('generation') if isinstance(current,dict) and exact_index.GENERATION_RE.fullmatch(str(current.get('generation',''))) else None
            gen=uid('gen')
            exact_index.begin_operation(gen_root,'generation',gen,action='build')
            new_shards=[]
            try:
                works_entries={}
                work_order=list(works.keys())
                for workid in work_order:
                    if workid in reused_works:
                        works_entries[workid]=dict(reused_works[workid])
                        continue
                    w=works[workid]
                    files=work_files[workid]
                    w['files']=files; w['available']=any(f['available'] and f['state']=='ready' for f in files)
                    shard_id,entry=exact_index.build_work_shard(
                        self,workid,w,files,edits,work_sigs[workid],
                        index_version=INDEX_VERSION,structure_version=ANALYZER_VERSION,
                        extract_version=EXTRACT_VERSION,scripture_index_version=SCRIPTURE_INDEX_VERSION,
                        section_registry=self._section_registry,
                    )
                    new_shards.append(shard_id)
                    works_entries[workid]=entry
                exact_index.publish_generation(
                    self,
                    previous_generation=prev_gen,
                    works_entries=works_entries,
                    work_order=work_order,
                    new_shards=new_shards,
                    curation_hash=curation_hash,
                    source_signature=source_signature,
                    extract_version=EXTRACT_VERSION,
                    index_version=INDEX_VERSION,
                    structure_version=ANALYZER_VERSION,
                    scripture_index_version=SCRIPTURE_INDEX_VERSION,
                    section_registry=self._section_registry,
                    gen_id=gen,
                )
            except BaseException:
                if self._active().get('generation')!=gen:
                    exact_index._cleanup_failed_build(gen_root,gen,new_shards)
                raise
            from .semantic_library import refresh_acquisition_statuses
            refresh_acquisition_statuses(self,cat)
            atomic_json(self.state/'catalog.json',cat)
            from .storage_maintenance import maintain_exact_generations, maintain_structure_caches
            exact_retention=maintain_exact_generations(self)
            retention=maintain_structure_caches(self)
            return {'changed':True,'extracted':extracted,'generation':gen,'rebuilt_works':len(new_shards),'reused_works':len(reused_works),'seconds':round(time.perf_counter()-start,3),'errors':errors,'exact_retention':exact_retention,'structure_retention':retention,**({'warnings':permission_warnings} if permission_warnings else {})}

    @staticmethod
    def _section_evidence(file,block,following=''):
        locator=block.get('locator',{}); member=locator.get('member','')
        anchor=locator.get('bookmark') or locator.get('element_id')
        if isinstance(anchor,list): anchor=anchor[0] if anchor else None
        native=stable('anchor',file['id'],member,anchor) if anchor else None
        signature=stable('section_signature',file['id'],block['text'].strip(),following.strip()[:1000])
        return native,signature

    def _prepare_section_registry(self):
        self._section_registry=read_json(self.state/'section-identities.json',{'schema_version':1,'records':{}})
        self._section_seen=set();self._section_lookup=collections.defaultdict(list)
        records=self._section_registry['records']
        # Migrate old derived IDs only when the old index supplies the same native
        # anchor or heading-plus-following-text evidence. Never match by occurrence.
        if not records and self._active():
            with self._db() as old:
                for section in old.execute('SELECT id,work_id,title FROM sections'):
                    blocks=[b for b in block_records.blocks_for_section(old,section['id'],limit=8) if not b.get('is_boilerplate')]
                    first=blocks[0] if blocks else None
                    if section['title']=='Front matter':
                        native='front:'+section['work_id'];signature=native
                    elif first and first['kind']=='heading':
                        following=next((b['text'] for b in blocks[1:] if b['kind']!='heading' and b['text'].strip()),'')
                        native,signature=self._section_evidence({'id':first['file_id']},first,following)
                    else: continue
                    records[section['id']]={'id':section['id'],'work_id':section['work_id'],'anchors':[native] if native else [],'signatures':[signature],'created_at':now(),'origin':'verified_index_migration','title':section['title'][:500]}
        for record in records.values():
            for key in record.get('anchors',[])+record.get('signatures',[]):
                self._section_lookup[(record['work_id'],key)].append(record['id'])

    def _section_identity(self,workid,title,file=None,block=None,following='',ambiguous=False):
        if block is None: native='front:'+workid;signature=native
        else: native,signature=self._section_evidence(file,block,following)
        if ambiguous:
            # Identical repeated headings and content cannot safely inherit an edit
            # after source bytes change. Retain their identity only within that version.
            anchor_key=block.get('stable_anchor_key')
            native=None;signature=stable('ambiguous_section',file['id'],file['sha256'],anchor_key if anchor_key is not None else block['ordinal'])
        choices=[]
        for key in [native,signature]:
            if key:
                choices=self._section_lookup.get((workid,key),[])
                if len(choices)==1 and choices[0] not in self._section_seen: break
                choices=[]
        sid=choices[0] if choices else uid('section');self._section_seen.add(sid)
        records=self._section_registry['records']
        record=records.setdefault(sid,{'id':sid,'work_id':workid,'anchors':[],'signatures':[],'created_at':now(),'origin':'source_anchor' if native else 'content_anchor'})
        for field,key in [('anchors',native),('signatures',signature)]:
            if key and key not in record[field]: record[field].append(key)
            if key and sid not in self._section_lookup[(workid,key)]: self._section_lookup[(workid,key)].append(sid)
        record.update(title=title[:500],identity_status='ambiguous_version_only' if ambiguous else 'source_anchored')
        if block: record.update(file_id=file['id'],source_locator=block.get('locator',{}))
        return sid

    def _index_work(self,db,w,files,edits):
        workid=w['id']; ordinal=0; section_no=0; passage_no=0; section=None; buffer=[]; occurrences=collections.Counter()
        block_writer=block_records.BlockWriter(workid)
        epub_spine_hrefs={}
        # Feasting prints contributors at the end of each essay and gathers
        # several essays' notes afterward. Analyze the ordered work, including
        # split-file seams, before assigning section and note ownership.
        from .feasting import analyze_feasting, block_key
        from .structure import prepare_work, index_work_structure
        extractions={}
        for source_file in files:
            if source_file.get('available') and source_file.get('state')=='ready':
                with gzip.open(self.state/'extractions'/source_file['cache'],'rt',encoding='utf-8') as inp:
                    extractions[source_file['id']]=json.load(inp)
        structure_report=prepare_work(self,w,files,extractions)
        credits=analyze_feasting(w,[(f,extractions[f['id']]['blocks'] if f['id'] in extractions else None) for f in files])
        from .native_notes import analyze_native_notes
        credits['notes']={**analyze_native_notes(w,files,extractions),**credits['notes']}
        source_sections={}; unowned_notes_section=None
        if credits.get('stats'):w['contributor_detection']=credits['stats']
        author_roles=[c.get('role') for c in w.get('contributors',[])]
        base_attr=('Contributor unverified; edited by '+w['author']) if 'editor' in author_roles else (w['author']+' (translator and commentator; underlying text has separate authorship)' if 'translator' in author_roles else w['author'])
        def begin(title,file=None,block=None,following='',ambiguous=False):
            nonlocal section,section_no
            sid=self._section_identity(workid,title,file,block,following,ambiguous); section_no+=1
            section={'id':sid,'title':title[:500]+('…' if len(title)>500 else ''),'attribution':base_attr,'profile':{},'identity_status':'ambiguous_version_only' if ambiguous else 'source_anchored'}
            source_key=block_key(file['id'],block['ordinal']) if file is not None and block is not None else None
            credit=credits['contributions'].get(source_key)
            if credit:
                section.update(attribution=credit['author'],heading_path=credit['heading_path'],source_bibliography=credit['source_bibliography'],attribution_evidence=credit['evidence'])
            for field in ('attribution','profile','bibliography','title','text_type'):
                e=edits.get((sid,field))
                if e:
                    section[field]=e['value']
                    if field in ('attribution','bibliography'):
                        section[field+'_status']=e.get('status','provisional')
                    if field=='bibliography':
                        author_event=e.get('field_events',{}).get('authors',e)
                        section['bibliography_authors_status']=author_event.get('status','provisional')
                        section['bibliography_authors_evidence']=author_event.get('evidence','')
            if not edits.get((sid,'attribution')):
                bibliography_event=edits.get((sid,'bibliography'),{})
                if section.get('bibliography',{}).get('type')=='scripture':
                    from .passage_curation import scripture_credit
                    section['scripture_credit']=scripture_credit(section['bibliography'],bibliography_event)
                    section['attribution']=section['scripture_credit']['attribution']
                elif section.get('bibliography',{}).get('authors'):
                    from .citations import _display
                    section['attribution']='; '.join(_display(person) for person in section['bibliography']['authors'])
            db.execute('INSERT INTO sections VALUES(?,?,?,?,?)',(sid,workid,section['title'],section_no,compact(section)))
            if source_key:source_sections[source_key]=section
            self._facets(db,sid,workid,section.get('profile',{}),edits.get((sid,'profile')))
        def flush():
            nonlocal buffer,passage_no
            if not buffer: return
            text='\n\n'.join(b['text'] for b in buffer); passage_no+=1
            pid=stable('passage',buffer[0]['id'],buffer[-1]['id'])
            info={'file_ids':list(dict.fromkeys(b['file_id'] for b in buffer)),'source_paths':list(dict.fromkeys(b['path'] for b in buffer)), 'location':buffer[0]['location'],'limitations':[],'kind':buffer[0]['kind']}
            if len(info['file_ids'])>1: info['location']+=' → '+buffer[-1]['location']
            meta=w.get('metadata',{})
            for k in ('source_quality_note','catalog_discrepancy','source_scope_note'):
                if meta.get(k): info['limitations'].append(str(meta[k]))
            if section['attribution'].startswith('Contributor unverified'): info['limitations'].append('Section contributor requires verification; the named people edit the volume.')
            if section.get('identity_status')=='ambiguous_version_only':info['limitations'].append('Repeated section has ambiguous identity; editorial corrections do not automatically transfer to changed source versions.')
            if section.get('continuity_warning'):info['limitations'].append(section['continuity_warning'])
            if any(b.get('extraction_warnings') for b in buffer): info['limitations'].append('Extraction has warnings; inspect source context.')
            from .pdf_ocr import summarize_blocks_ocr
            ocr_summary=summarize_blocks_ocr(buffer)
            if ocr_summary:
                info['ocr']=ocr_summary
                if ocr_summary['low_confidence']:
                    if ocr_summary.get('low_confidence_text',bool(ocr_summary.get('low_confidence_block_count'))):
                        min_tc=ocr_summary.get('min_text_confidence',ocr_summary.get('min_confidence'))
                        tsuffix=f' (lowest confidence {int(round(min_tc*100))}%)' if isinstance(min_tc,(int,float)) and not isinstance(min_tc,bool) else ''
                        info['limitations'].append(
                            f'This passage contains low-confidence OCR text{tsuffix}; verify exact wording against the original scanned PDF before quoting or citing.'
                        )
                    if ocr_summary.get('low_confidence_folio'):
                        min_fc=ocr_summary.get('min_folio_confidence')
                        fsuffix=f' (confidence {int(round(min_fc*100))}%)' if isinstance(min_fc,(int,float)) and not isinstance(min_fc,bool) else ''
                        info['limitations'].append(
                            f'A printed page folio on this passage came from low-confidence OCR{fsuffix}; verify the printed page against the original scanned PDF.'
                        )
            from .passage_curation import passage_credit, credit_limitations
            credit=passage_credit(pid,edits)
            attribution=credit['attribution'] if credit else section['attribution']
            info['limitations']=credit_limitations(info['limitations'],credit or section.get('scripture_credit'))
            type_event=edits.get((pid,'text_type')) or edits.get((section['id'],'text_type'))
            bibliography_event=edits.get((pid,'bibliography')) or edits.get((section['id'],'bibliography'),{})
            bibliography=bibliography_event.get('value',{})
            scripture_classification=None
            if bibliography.get('type')=='scripture':
                from .passage_curation import scripture_credit
                scripture_classification=scripture_credit(bibliography,bibliography_event)
            info['text_type']=type_event['value'] if type_event else ('scripture' if bibliography.get('type')=='scripture' else 'unknown')
            info['text_type_status']=type_event.get('status') if type_event else ('confirmed' if scripture_classification and scripture_classification['verified'] else 'unknown')
            if type_event and (type_event.get('status')!='confirmed' or not type_event.get('evidence')):
                info['limitations'].append('Text type is provisional or disputed; inspect the source before relying on it.')
            from .passage_segments import segments_for_passage, segment_summary, segment_conflict
            segments=segments_for_passage(pid,edits,buffer)
            if conflict:=segment_conflict(pid,edits):info['limitations'].append(conflict)
            if segments:
                summary=segment_summary(segments);info.update(summary)
                attribution=summary['attribution'];info['attribution_scope']='segments'
                segment_event=segments[0]['event'];info['text_type_status']=segment_event.get('status','provisional')
                info['limitations']=credit_limitations(info['limitations'],{'attribution':attribution,'event':segment_event})
                if any(s['text_type']=='unknown' or 'unverified' in s['attribution'].lower() for s in segments):
                    info['limitations'].append('A described portion still has unresolved text type or attribution; consult its source notes.')
                info['limitations'].append('This passage contains separately credited portions. Use its component citations for the portion quoted.')
                for segment in segments:
                    for block in segment['blocks']:
                        updates={'attribution':segment['attribution'],'attribution_scope':'segment','text_type':segment['text_type'],'segment_id':segment['segment_id'],'passage_id':pid}
                        block.update(updates)
                        block_writer.update_block(block['id'],updates)
            if not segments:
                if credit:info['attribution_scope']='passage'
                for block in buffer:
                    updates={'text_type':info['text_type']}
                    if credit:
                        updates.update(attribution=attribution,attribution_scope='passage')
                    block.update(updates)
                    block_writer.update_block(block['id'],updates)
            if (pid,'notes') in edits:info['notes']=edits[(pid,'notes')]['value']
            boiler=int(all(b.get('is_boilerplate') or not b['text'].strip() for b in buffer))
            db.execute('INSERT INTO passages VALUES(?,?,?,?,?,?,?,?,?,?,?)',(pid,workid,section['id'],passage_no,buffer[0]['global_ordinal'],buffer[-1]['global_ordinal'],text,section['title'],str(attribution),boiler,compact(info)))
            buffer=[]
        begin('Front matter')
        source_sections['front:'+workid]=section
        self._facets(db,workid,workid,w.get('profile',{}),edits.get((workid,'profile')))
        continuity_gap=False
        for f in files:
            if not f.get('available') or f.get('state')!='ready':
                flush();continuity_gap=True
                continue
            if f['id'] in extractions:
                extraction=extractions[f['id']]
            else:
                with gzip.open(self.state/'extractions'/f['cache'],'rt',encoding='utf-8') as inp:
                    extraction=json.load(inp)
            f['extraction_warnings']=extraction.get('warnings',[]);f['block_count']=len(extraction['blocks']);f['illustration_count']=len(extraction.get('images',[]))
            if str(f.get('path','')).lower().endswith('.epub'):
                from .bookshare_links import spine_hrefs_from_extraction_metadata
                spine_map=spine_hrefs_from_extraction_metadata(extraction.get('metadata'))
                if spine_map:
                    epub_spine_hrefs[f['id']]=spine_map
            block_writer.register_file(f['id'],f['path'],f['extraction_warnings'])
            source_blocks=extraction['blocks']; heading_evidence={}; evidence_counts=collections.Counter()
            if not any(b['text'].strip() and not b.get('is_boilerplate') for b in source_blocks):
                flush();continuity_gap=True
            # A verified Word-part seam may end in a bare pericope heading. The
            # next part continues its scripture text; retain that logical identity.
            if w['title'].startswith('Feasting on the Gospels') and source_blocks:
                last=next((b for b in reversed(source_blocks) if b['text'].strip() and not b.get('is_boilerplate')),None)
                if last and last['kind']=='paragraph' and re.fullmatch(r'(?:Matthew|Mark|Luke|John) \d+:\d+[–-]\d+',last['text'].strip()):
                    last['kind']='heading';last['level']=1;last['heading_path']=[last['text'].strip()]
                    last['heading_evidence']={'origin':'split_part_boundary','status':'provisional','evidence':'Standalone Gospel pericope reference at a Word-part boundary; original paragraph is retained in extraction cache.'}

            for i,b in enumerate(source_blocks):
                if b['kind']=='heading' and b['text'].strip() and not b.get('is_boilerplate'):
                    following=''
                    for candidate_i in range(i+1,len(source_blocks)):
                        candidate=source_blocks[candidate_i]
                        if candidate['kind']=='heading' and not candidate.get('is_boilerplate'): break
                        if candidate['text'].strip() and not candidate.get('is_boilerplate'):
                            following=candidate['text'];break
                    native,signature=self._section_evidence(f,b,following)
                    heading_evidence[b['ordinal']]=(following,native or signature);evidence_counts[native or signature]+=1
            ocr_to_native_seam=False
            for b in source_blocks:
                # Break passage and attribution continuity across unreadable/image-only PDF pages.
                if b.get('kind')=='pagebreak':
                    if b.get('unreadable_page') or (b.get('locator') or {}).get('break_type')=='pdf_unreadable_page':
                        flush()
                        continuity_gap=True
                        ocr_to_native_seam=False
                    elif b.get('ocr_to_native_boundary'):
                        flush()
                        ocr_to_native_seam=True
                # Heading boundaries are logical; a Word-part boundary is not.
                if b['kind']=='heading' and b['text'].strip() and not b.get('is_boilerplate'):
                    following,key=heading_evidence[b['ordinal']]
                    flush(); begin(b['text'].strip(),f,b,following,evidence_counts[key]>1)
                    continuity_gap=False
                    ocr_to_native_seam=False
                elif continuity_gap and b['text'].strip() and not b.get('is_boilerplate'):
                    flush();begin('Continuation after unavailable source part',f,b)
                    section['continuity_warning']='An unavailable or unreadable source part interrupts the section boundary; contributor continuity requires verification.'
                    db.execute('UPDATE sections SET data=? WHERE id=?',(compact(section),section['id']))
                    continuity_gap=False
                    ocr_to_native_seam=False
                elif ocr_to_native_seam and b['text'].strip() and not b.get('is_boilerplate'):
                    # Preserve an existing durable continuation section/unit anchor created before
                    # an earlier scanned gap was filled via OCR, without splitting fresh imports or
                    # hijacking any non-continuation heading that shares the same signature.
                    seam_native,seam_sig=self._section_evidence(f,b,'')
                    blk_page=(b.get('locator') or {}).get('pdf_page')
                    existing_sid=None
                    for key in (seam_native,seam_sig):
                        if key:
                            seam_choices=self._section_lookup.get((workid,key),[])
                            if len(seam_choices)==1 and seam_choices[0] not in self._section_seen:
                                cand_sid=seam_choices[0]
                                cand_rec=self._section_registry['records'].get(cand_sid,{})
                                cand_title=cand_rec.get('title')
                                cand_file=cand_rec.get('file_id')
                                cand_page=(cand_rec.get('source_locator') or {}).get('pdf_page')
                                if (
                                    cand_title in ('Continuation after unavailable source part','Continuation after recognized scan')
                                    and cand_file in (None,f['id'])
                                    and (cand_page is None or blk_page is None or cand_page==blk_page)
                                ):
                                    existing_sid=cand_sid
                                break
                    if existing_sid is not None:
                        flush(); begin('Continuation after recognized scan',f,b)
                    ocr_to_native_seam=False
                normal_section=section
                note=credits['notes'].get(block_key(f['id'],b['ordinal']))
                if note:
                    flush()
                    owner_section=source_sections.get(note.get('owner'))
                    if owner_section is None:
                        if unowned_notes_section is None:
                            begin('Source notes — contributor unresolved',f,b)
                            section['attribution']='Contributor unverified'
                            db.execute('UPDATE sections SET data=? WHERE id=?',(compact(section),section['id']))
                            unowned_notes_section=section
                        section=unowned_notes_section
                    else:
                        section=owner_section
                    b={**b,'kind':'note','source_heading_path':b.get('heading_path',[]),
                       'heading_path':section.get('heading_path',[]),'note_ownership':note}
                ordinal+=1; anchor_key=b.get('stable_anchor_key'); bid=stable('block',f['id'],f['sha256'],anchor_key if anchor_key is not None else b['ordinal'])
                rec={**b,'id':bid,'file_id':f['id'],'path':f['path'],'location':location(b,f),'global_ordinal':ordinal,'attribution':b.get('attribution') or section['attribution']}
                if extraction.get('warnings'): rec['extraction_warnings']=extraction['warnings']
                block_writer.add_block(bid,section['id'],ordinal,f['id'],b['text'],rec)
                if not b['text'].strip():
                    if note:section=normal_section
                    continue
                if buffer and (buffer[-1].get('is_boilerplate')!=b.get('is_boilerplate') or buffer[-1].get('text_source')!=b.get('text_source') or b['kind']=='note'): flush()
                buffer.append(rec)
                if sum(len(x['text']) for x in buffer)>=1800 or b['kind'] in ('table','note'): flush()
                if note:section=normal_section
        flush()
        block_writer.flush(db)
        if epub_spine_hrefs:
            existing_spine_row=db.execute("SELECT value FROM metadata WHERE key='epub_spine_hrefs'").fetchone()
            merged_spine={}
            if existing_spine_row and existing_spine_row[0]:
                try:
                    parsed_spine=json.loads(existing_spine_row[0])
                    if isinstance(parsed_spine,dict): merged_spine.update(parsed_spine)
                except (ValueError,TypeError):
                    pass
            merged_spine.update(epub_spine_hrefs)
            db.execute("INSERT OR REPLACE INTO metadata VALUES('epub_spine_hrefs',?)",(compact(merged_spine),))
        index_work_structure(db,w,files,structure_report)

    def _facets(self,db,target,work,profile,event):
        for facet,values in profile.items():
            if facet not in FACETS: continue
            if isinstance(values,str): values=[values]
            provenance=(event or {}).get('field_events',{}).get(facet,event or {})
            for v in values:
                db.execute('INSERT INTO facets VALUES(?,?,?,?,?,?,?)',(target,work,facet,str(v),provenance.get('origin','catalog'),provenance.get('status','provisional'),provenance.get('evidence','')))

    def _freshness(self,cat):
        inventory=self._inventory(); known={f['path']:f for f in cat['files'].values()}
        added=[p for p in inventory if p not in known]
        changed=[p for p,s in inventory.items() if p in known and (s['size']!=known[p].get('size') or s['mtime_ns']!=known[p].get('mtime_ns') or known[p].get('state') not in ('ready','needs_ocr'))]
        removed=[p for p,f in known.items() if f.get('available') and p not in inventory]
        return {'fresh':not(added or changed or removed),'added':added[:50],'changed':changed[:50],'removed':removed[:50],'counts':{'added':len(added),'changed':len(changed),'removed':len(removed)},'method':'directory entries and stat; no source content opened'}

    def status(self):
        cat=self._catalog(); works,edits=self._effective(cat); current=self._active()
        result={'root':str(self.root),'state':str(self.state),'generation':current.get('generation'),'built_at':current.get('built_at'),'books':len(works),'files':len(cat['files']),'ready_files':sum(f.get('available') and f.get('state')=='ready' for f in cat['files'].values()),'metadata_pending':sum(w.get('metadata_pending',True) for w in works.values()),'failures':[{'path':f['path'],'error':f.get('error')} for f in cat['files'].values() if f.get('state')=='failed'],'needs_ocr_files':[{'path':f['path'],'error':f.get('error'),'pdf_text_layer':f.get('pdf_text_layer')} for f in cat['files'].values() if f.get('state')=='needs_ocr'],'missing_files':[f['path'] for f in cat['files'].values() if not f.get('available')],'freshness':self._freshness(cat),'semantic':read_json(self.state/'semantic.json',{'state':'awaiting_pilot_review','coverage_books':0,'engine':None})}
        from .budget import Budget
        result['budget']=Budget(self.state).report()
        from .public_config import settings_status
        result['settings']=settings_status(self)
        from .semantic_library import status as semantic_status
        result['semantic']=semantic_status(self)
        from .disk_guard import disk_space_report
        result['disk']=disk_space_report(self)
        from .ai_permissions import permission_summary, review_coverage_summary
        result['ai_permissions']=permission_summary(self,catalog=cat)
        result['ai_review']=review_coverage_summary(self,works,catalog=cat,local_only_ids=set(result['ai_permissions']['local_only_work_ids']))
        from .citation_status import metadata_coverage
        result['citations']=metadata_coverage(works,edits,local_only_work_ids=result['ai_permissions']['local_only_work_ids'])
        from .pdf_ocr import ocr_availability
        ocr_files=[f for f in cat['files'].values() if f.get('available') and isinstance((f.get('pdf_text_layer') or {}).get('ocr'),dict)]
        result['ocr']={
            'availability': ocr_availability(self._ocr_backend),
            'files_with_ocr': sum(int((f.get('pdf_text_layer') or {}).get('pages_recognized_by_ocr',0))>0 for f in ocr_files),
            'pages_recognized': sum(int((f.get('pdf_text_layer') or {}).get('pages_recognized_by_ocr',0)) for f in ocr_files),
            'low_confidence_blocks': sum(int(((f.get('pdf_text_layer') or {}).get('ocr') or {}).get('low_confidence_block_count',0)) for f in ocr_files),
            'total_duration_ms': sum(int(((f.get('pdf_text_layer') or {}).get('ocr') or {}).get('duration_ms',0)) for f in ocr_files),
        }
        source_signature=catalog_signature(cat)
        from .scripture_refs import SCRIPTURE_INDEX_VERSION
        from .structure import ANALYZER_VERSION
        result['index_pending']=bool(current and (current.get('source_signature')!=source_signature or current.get('index_version')!=INDEX_VERSION or current.get('structure_version')!=ANALYZER_VERSION or current.get('scripture_index_version')!=SCRIPTURE_INDEX_VERSION))
        result['extraction_warnings']=[{'path':f['path'],'warnings':f.get('extraction_warnings',[])} for f in cat['files'].values() if f.get('extraction_warnings')]
        result['curation_pending']=(digest(self.state/'curation.jsonl') if (self.state/'curation.jsonl').exists() else '')!=current.get('curation_hash','')
        if current:
            with self._db() as db:
                curated_targets={e['target_id'] for e in self._curation()}
                passage_targets={target for target in curated_targets if target.startswith('passage_')}
                if getattr(db,'is_sharded',False):
                    result['passages']=db.manifest['totals']['nonboilerplate_passages']
                    result['sections']=db.manifest['totals']['sections']
                    orphaned=set()
                    for target in curated_targets:
                        if target.startswith('section_') and db.find_owner('section',target) is None:
                            orphaned.add(target)
                        elif target.startswith('passage_') and db.find_owner('passage',target) is None:
                            orphaned.add(target)
                else:
                    result['passages']=db.execute('SELECT count(*) FROM passages WHERE boilerplate=0').fetchone()[0]
                    result['sections']=db.execute('SELECT count(*) FROM sections').fetchone()[0]
                    active_sections={r[0] for r in db.execute('SELECT id FROM sections')}
                    active_passages={r[0] for r in db.execute('SELECT id FROM passages')} if passage_targets else set()
                    orphaned={target for target in curated_targets if (target.startswith('section_') and target not in active_sections) or (target.startswith('passage_') and target not in active_passages)}
                from .passage_history import resolve
                retained={target for target in orphaned if target.startswith('passage_') and resolve(self,target,db)}
                orphaned-=retained
                result['historical_passage_curation_count']=len(retained)
                result['orphaned_curation_count']=len(orphaned);result['orphaned_curation']=sorted(orphaned)[:50]
                result['orphaned_passage_curation_count']=len(orphaned & passage_targets)
                reports=[{'work_id':r['id'],'title':r['title'],**json.loads(r['data']).get('structure',{'state':'not_analyzed'})} for r in db.execute('SELECT id,title,data FROM works')]
                result['structure']={'books':len(reports),'supported':sum(r.get('state')=='supported' for r in reports),
                                     'needs_review':sum(r.get('state')=='needs_review' for r in reports),'reports':reports,
                                     'review_books':[r for r in reports if r.get('state')=='needs_review']}
        return result

    def focuses(self):
        return [read_json(p) for p in sorted((self.state/'focuses').glob('*.json'))]

    def save_focus(self,id,data):
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}',id): raise ValueError('Focus ID must use lowercase letters, digits, and hyphens.')
        if data.get('breadth','balanced') not in ('focused','balanced','exploratory'): raise ValueError('Unknown breadth.')
        for field in ('subjects','forms','books','related_subjects'):
            if field in data and (not isinstance(data[field],list) or any(not isinstance(x,str) for x in data[field])): raise ValueError(field+' must be a list of strings.')
        with writer(self.state):
            self._initialize(); record={**data,'id':id,'updated_at':now()}; atomic_json(self.state/'focuses'/(id+'.json'),record)
        return record

    def _validated_annotation(self,target_id,data):
        field=data.get('field')
        if field not in {'profile','bibliography','title','author','attribution','contributors','coverage','notes','text_type','segments'}: raise ValueError('Unsupported annotation field.')
        if data.get('origin','user') not in ('user','codex','import'): raise ValueError('Unknown origin.')
        if data.get('status','provisional') not in ('provisional','confirmed','disputed'): raise ValueError('Unknown annotation status.')
        if not data.get('evidence'): raise ValueError('Include source evidence or an explicit editorial rationale.')
        if field=='profile':
            if not isinstance(data.get('value'),dict): raise ValueError('Profile must be an object.')
            for facet,values in data['value'].items():
                if facet not in FACETS or not isinstance(values,list) or any(not isinstance(v,str) for v in values): raise ValueError('Profile facets must be known facet names with lists of strings.')
        value=data.get('value')
        if field=='text_type':
            from .passage_segments import validate_text_type
            validate_text_type(value)
        if field=='bibliography':
            from .citations import validate_bibliography
            validate_bibliography(value)
        if field in ('title','author','attribution') and (not isinstance(value,str) or not value.strip() or len(value)>2000): raise ValueError(field+' must be a nonempty string of at most 2000 characters.')
        if field=='notes' and (not isinstance(value,str) or len(value)>20000): raise ValueError('Notes must be text of at most 20000 characters.')
        if field=='contributors' and (not isinstance(value,list) or len(value)>200 or any(not isinstance(c,dict) or not isinstance(c.get('name'),str) or not c['name'].strip() or not isinstance(c.get('role'),str) or not c['role'].strip() for c in value)): raise ValueError('Contributors must be a list of named people with roles.')
        if field=='coverage' and not isinstance(value,(list,dict)): raise ValueError('Coverage must be a list or object with source evidence.')
        exists=target_id in self._catalog()['works']
        if exists and field=='text_type':
            raise ValueError('Text type belongs to a section or passage, not a whole book that may mix kinds of content.')
        is_passage=False
        if not exists:
            with self._db() as db:
                exists=bool(db.execute('SELECT 1 FROM sections WHERE id=?',(target_id,)).fetchone())
                if not exists:
                    is_passage=bool(db.execute('SELECT 1 FROM passages WHERE id=?',(target_id,)).fetchone());exists=is_passage
        if not exists: raise ValueError('Unknown work, section, or passage ID.')
        if is_passage and field not in {'bibliography','attribution','notes','text_type','segments'}:
            raise ValueError('Passage annotations support only bibliography, attribution, notes, text_type, and segments.')
        if field=='segments':
            if not is_passage: raise ValueError('Source segments belong to a passage, not a whole book or section.')
            from .passage_segments import validate_segments
            with self._db() as db:
                p=db.execute('SELECT * FROM passages WHERE id=?',(target_id,)).fetchone()
                rows=block_records.blocks_in_range(db,p['work_id'],p['first_ordinal'],p['last_ordinal'])
            validate_segments(value,rows)
        rec={**data,'id':uid('edit'),'target_id':target_id,'origin':data.get('origin','user'),'status':data.get('status','provisional'),'created_at':now()}
        return rec

    def annotate(self,target_id,data,*,project_id=None,actor=None,producer='reading_room',request_id=None,request_signature=None):
        from . import work_records
        from .work_record import Actor, validate_producer
        if not isinstance(data,dict):
            raise ValueError('Annotation must be a JSON object.')
        if actor is not None:
            Actor.from_dict(actor)
        validate_producer(producer)
        data_request_id=data.get('request_id')
        if request_id is not None and data_request_id not in (None,'',request_id):
            raise ValueError('Conflicting annotation request_id values.')
        raw_request_id=request_id if request_id is not None else data_request_id
        cleaned_request_id=None
        if raw_request_id is not None and raw_request_id!='':
            if not isinstance(raw_request_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',raw_request_id):
                raise ValueError('Annotation request_id must be a valid identifier.')
            cleaned_request_id=raw_request_id
        cleaned_signature=None
        if request_signature is not None and request_signature!='':
            if not isinstance(request_signature,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',request_signature):
                raise ValueError('Annotation request_signature must be a valid identifier.')
            cleaned_signature=request_signature
        clean_data={k:v for k,v in data.items() if k not in (*self._INTERNAL_CURATION_KEYS,'request_id')}
        with writer(self.state):
            from .usage_migration import recover_pending_migrations_if_needed_locked
            recover_pending_migrations_if_needed_locked(self)
            if cleaned_request_id is not None:
                existing_rec=next((e for e in self._curation() if e.get('request_id')==cleaned_request_id),None)
                if existing_rec is not None:
                    if existing_rec.get('target_id')!=target_id:
                        raise ValueError('That request_id was already used for a different target.')
                    submitted_origin=clean_data.get('origin','user')
                    submitted_status=clean_data.get('status','provisional')
                    existing_sig=existing_rec.get('request_signature')
                    payload_mismatch=(
                        existing_sig!=cleaned_signature
                        if (cleaned_signature is not None and existing_sig is not None)
                        else existing_rec.get('value')!=clean_data.get('value')
                    )
                    if (
                        existing_rec.get('field')!=clean_data.get('field')
                        or payload_mismatch
                        or existing_rec.get('status')!=submitted_status
                        or existing_rec.get('evidence')!=clean_data.get('evidence')
                        or existing_rec.get('origin')!=submitted_origin
                    ):
                        raise ValueError('That request_id was already used for a different annotation.')
                    work_entry=work_records.recover_annotation_by_request_id_locked(self,target_id,existing_rec)
                    public_existing={k:v for k,v in existing_rec.items() if k not in self._INTERNAL_CURATION_KEYS}
                    out={**public_existing,'index_refresh_required':True,'duplicate':True}
                    if work_entry is not None:
                        out['work_record_entry']=work_entry
                    return out
            rec=self._validated_annotation(target_id,clean_data)
            if cleaned_request_id is not None:
                rec['request_id']=cleaned_request_id
                if cleaned_signature is not None:
                    rec['request_signature']=cleaned_signature
            if cleaned_request_id is None:
                recovered=work_records.recover_pending_annotation_activity_locked(
                    self,project_id,target_id,rec,actor=actor,producer=producer
                )
                if recovered is not None:
                    existing_rec,work_entry=recovered
                    public_existing={k:v for k,v in existing_rec.items() if k not in self._INTERNAL_CURATION_KEYS}
                    return {**public_existing,'index_refresh_required':True,'duplicate':True,'work_record_entry':work_entry}
            project=work_records.preflight_project_activity(
                self,project_id,actor=actor,producer=producer,_writer_held=True
            )
            prepared=None
            entry_id=None
            pending_id=None
            if project is not None:
                prepared=work_records.prepare_annotation_activity(
                    self,project['id'],target_id,rec,actor=actor,producer=producer
                )
                if prepared is not None:
                    entry_id=stable('wre_ann',project['id'],rec['id'])
                    fingerprint=work_records.annotation_recovery_fingerprint(
                        project['id'],target_id,rec,actor=actor,producer=producer
                    )
                    pending_id=work_records.stage_pending_activity_locked(
                        self,
                        kind='annotation',
                        project_id=project['id'],
                        entry_id=entry_id,
                        primary_key={'annotation_id':rec['id'],'fingerprint':fingerprint},
                        prepared=prepared,
                    )
            decision_actor=actor if actor is not None else (Actor.agent('Codex') if rec.get('origin')=='codex' else None)
            decision_project_id=project['id'] if project is not None else (project_id if isinstance(project_id,str) and project_id.strip() else None)
            rec['work_record_decision']=work_records.build_work_record_decision(
                project_id=decision_project_id,
                authorized=bool(prepared is not None and project is not None and entry_id is not None),
                entry_id=entry_id,
                actor=decision_actor,
                producer=producer,
                work_record_generation=(
                    work_records.project_work_record_generation_locked(self,project['id'])
                    if project is not None
                    else 0
                ),
            )
            append_jsonl(self.state/'curation.jsonl',rec)
            result={**{k:v for k,v in rec.items() if k not in self._INTERNAL_CURATION_KEYS},'index_refresh_required':True}
            if prepared is not None and project is not None and entry_id is not None and pending_id is not None:
                work_entry=work_records.record_project_activity(
                    self,
                    project['id'],
                    **prepared,
                    entry_id=entry_id,
                    _writer_held=True,
                    _idempotent=True,
                    _flush_pending=False,
                )
                work_records.clear_pending_activity_locked(self,project['id'],pending_id)
                if work_entry is not None:
                    result['work_record_entry']=work_entry
        return result

    def recover_annotation_request(self,target_id,request_id,*,field=None,submitted_patch=None,evidence=None,request_signature=None):
        """Recover a previously committed annotation request when a form retry computes no net diff."""
        from . import work_records
        if not isinstance(request_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',request_id):
            raise ValueError('Annotation request_id must be a valid identifier.')
        cleaned_signature=None
        if request_signature is not None and request_signature!='':
            if not isinstance(request_signature,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',request_signature):
                raise ValueError('Annotation request_signature must be a valid identifier.')
            cleaned_signature=request_signature
        with writer(self.state):
            from .usage_migration import recover_pending_migrations_if_needed_locked
            recover_pending_migrations_if_needed_locked(self)
            existing_rec=next((e for e in self._curation() if e.get('request_id')==request_id),None)
            if existing_rec is None:
                return None
            if existing_rec.get('target_id')!=target_id:
                raise ValueError('That request_id was already used for a different target.')
            if field is not None and existing_rec.get('field')!=field:
                raise ValueError('That request_id was already used for a different annotation.')
            if evidence is not None and existing_rec.get('evidence')!=evidence:
                raise ValueError('That request_id was already used for a different annotation.')
            existing_sig=existing_rec.get('request_signature')
            if cleaned_signature is not None and existing_sig is not None:
                if existing_sig!=cleaned_signature:
                    raise ValueError('That request_id was already used for a different annotation.')
            elif submitted_patch is not None:
                existing_value=existing_rec.get('value')
                if not isinstance(existing_value,dict) or any(submitted_patch.get(k)!=v for k,v in existing_value.items()):
                    raise ValueError('That request_id was already used for a different annotation.')
            work_entry=work_records.recover_annotation_by_request_id_locked(self,target_id,existing_rec)
            public_existing={k:v for k,v in existing_rec.items() if k not in self._INTERNAL_CURATION_KEYS}
            out={**public_existing,'index_refresh_required':True,'duplicate':True}
            if work_entry is not None:
                out['work_record_entry']=work_entry
            return out

    def intake(self,path,context=None,*,review_metadata=None,local_only=False,ai_permission=None,ai_permission_reason=None,ai_permission_origin=None,confirm_less_restrictive=False):
        from .intake import enqueue_intake
        return enqueue_intake(self,path,context,review_metadata=review_metadata,local_only=local_only,ai_permission=ai_permission,ai_permission_reason=ai_permission_reason,ai_permission_origin=ai_permission_origin,confirm_less_restrictive=confirm_less_restrictive)

    def ai_permission(self,work_id,*,catalog=None):
        from .ai_permissions import work_permission
        return work_permission(self,work_id,catalog=catalog)

    def set_ai_permission(self,work_id,permission,*,reason,origin='user_choice',confirm_less_restrictive=False,expected_version=None):
        from .ai_permissions import set_work_permission
        return set_work_permission(self,work_id,permission,reason=reason,origin=origin,confirm_less_restrictive=confirm_less_restrictive,expected_version=expected_version)

    def set_intake_ai_permission(self,intake_id,permission,*,reason,origin='user_choice',confirm_less_restrictive=False,expected_version=None):
        from .intake import set_intake_permission
        return set_intake_permission(self,intake_id,permission,reason=reason,origin=origin,confirm_less_restrictive=confirm_less_restrictive,expected_version=expected_version)

    def restricted_local_semantic_status(self,*,cache_dir=None):
        from .local_embeddings import restricted_local_status
        return restricted_local_status(self,cache_dir=cache_dir)

    def configure_restricted_local_semantic(self,candidate_id=None,*,enabled=True):
        from .local_embeddings import configure_restricted_local
        return configure_restricted_local(self,candidate_id,enabled=enabled)

    def build_local_only_semantic(self,candidate_id=None,**kwargs):
        from .local_embeddings import build_local_only_index
        return build_local_only_index(self,candidate_id,**kwargs)

    def semantic_source_coverage(self,work_id=None):
        from .semantic_library import source_coverage
        return source_coverage(self,work_ids=[work_id] if work_id is not None else None)

    def review_intake(self,intake_id,*,expected_version=None):
        from .intake import authorize_review
        return authorize_review(self,intake_id,expected_version=expected_version)

    def intake_status(self,intake_id=None):
        from .intake import intake_status
        return intake_status(self,intake_id)

    def pause_intake(self,intake_id,*,expected_version=None):
        from .intake import pause_intake
        return pause_intake(self,intake_id,expected_version=expected_version)

    def resume_intake(self,intake_id,*,expected_version=None):
        from .intake import resume_intake
        return resume_intake(self,intake_id,expected_version=expected_version)

    def undo_intake(self,intake_id,*,event_id=None,expected_version=None):
        from .intake import undo_intake
        return undo_intake(self,intake_id,event_id=event_id,expected_version=expected_version)

    def run_intake_exact(self,intake_id):
        from .intake import run_exact
        return run_exact(self,intake_id)

    def audit_intake_provenance(self,*,missing_only=False):
        from .intake_provenance import audit_intake_provenance
        return audit_intake_provenance(self,missing_only=missing_only)

    def set_work_provenance(self,work_id,*,provider='bookshare',provider_id=None,source_url=None,source_label=None,replace=False):
        from .intake_provenance import set_work_provenance
        return set_work_provenance(self,work_id,provider=provider,provider_id=provider_id,source_url=source_url,source_label=source_label,replace=replace)

    def review_context(self,target_id):
        from .review import review_context
        return review_context(self,target_id)

    def review_draft(self,target_id):
        from .review import load_draft
        return load_draft(self,target_id)

    def save_review_draft(self,target_id,changes,*,revision,expected_version=0):
        from .review import save_draft
        return save_draft(self,target_id,changes,revision=revision,expected_version=expected_version)

    def decide_review(self,target_id,item_id,action,*,revision,expected_version,replace=False,edited_change=None):
        from .review import decide_review
        return decide_review(self,target_id,item_id,action,revision=revision,expected_version=expected_version,replace=replace,edited_change=edited_change)

    def review_recommendations(self,target_id):
        from .review_guidance import recommendations
        return recommendations(self.review_context(target_id),self.review_draft(target_id))

    def decide_recommendation(self,target_id,recommendation_id,action,*,revision,expected_version,selected_item_ids=None,replace=False):
        from .review import decide_recommendation
        return decide_recommendation(self,target_id,recommendation_id,action,revision=revision,expected_version=expected_version,
                                     selected_item_ids=selected_item_ids,replace=replace)

    def review_recommendation_preview(self,target_id,recommendation_id,selected_item_ids=None):
        from .review_guidance import recommendations,preview_recommendation
        context,draft=self.review_context(target_id),self.review_draft(target_id)
        recommendation=next((item for item in recommendations(context,draft) if item['id']==recommendation_id),None)
        if recommendation is None:
            raise ValueError('This recommendation is no longer available.')
        return preview_recommendation(self,context,draft,recommendation,selected_item_ids)

    def discard_review_draft(self,target_id,*,expected_version):
        from .review import discard_draft
        return discard_draft(self,target_id,expected_version=expected_version)

    def rebase_review_draft(self,target_id,*,expected_version):
        from .review import rebase_draft
        return rebase_draft(self,target_id,expected_version=expected_version)

    def store_review_suggestions(self,target_id,result,*,revision):
        from .review import store_suggestions
        return store_suggestions(self,target_id,result,revision=revision)

    def apply_review(self,target_id,selected_fields,*,revision,expected_version,request_id,changes=None,project_id=None,actor=None,producer='reading_room'):
        from .review import apply_review
        return apply_review(self,target_id,selected_fields,revision=revision,expected_version=expected_version,request_id=request_id,changes=changes,project_id=project_id,actor=actor,producer=producer)

    def books(self,query='',facet=None,limit=50,offset=0):
        limit=max(1,min(int(limit),100)); offset=max(0,int(offset))
        return self._catalog_books(query,facet)[offset:offset+limit]

    def browse_books(self,query='',facet=None,sort='title',limit=50,offset=0):
        from .catalog import page
        return page(self._catalog_books(query,facet,structured_creators=True),sort=sort,limit=limit,offset=offset)

    def _catalog_books(self,query='',facet=None,*,structured_creators=False):
        with self._db() as db:
            if getattr(db,'is_sharded',False):
                rows=sorted(db.execute('SELECT title,data FROM works').fetchall(),key=lambda r:r['title'])
            else:
                rows=db.execute('SELECT data FROM works ORDER BY title').fetchall()
        from .bookshare_links import work_bookshare_reader_url
        books=[json.loads(r['data']) for r in rows]
        for book in books:
            if reader_url:=work_bookshare_reader_url(book):
                book['bookshare_reader_url']=reader_url
        if structured_creators:
            # Match form suggestions, which expose saved book bibliography
            # corrections immediately without requiring a source/index rebuild.
            _,edits=self._effective({'works':{}})
            for book in books:
                correction=edits.get((book['id'],'bibliography'),{}).get('value',{})
                if correction: book['bibliography']={**book.get('bibliography',{}),**correction}
        if query:
            from .catalog import creator_text
            books=[b for b in books if norm(query) in norm(b['title']+' '+(creator_text(b) if structured_creators else (b.get('author') or '')))]
        if facet:
            if isinstance(facet,str):facet={'subject':facet}
            eligible={b['id'] for b in books}
            with self._db() as db:
                for key,value in facet.items():
                    if not value:continue
                    if key in ('subject','form'):
                        matches={r[0] for r in db.execute('SELECT DISTINCT work_id FROM facets WHERE facet=? AND value=? COLLATE NOCASE',(key+'s',value))}
                    elif key=='author':
                        matches={b['id'] for b in books if norm(value) in norm(b['author']) or any(norm(value) in norm(c.get('name','')) for c in b.get('contributors',[]))}
                        matches.update(r['work_id'] for r in db.execute('SELECT DISTINCT work_id,attribution FROM passages') if norm(value) in norm(r['attribution']))
                    else:matches={b['id'] for b in books if self._filter_work(b,{key:value})}
                    eligible.intersection_update(matches)
            books=[b for b in books if b['id'] in eligible]
        return books

    def book(self,id,section_offset=0,section_limit=100):
        section_offset=max(0,int(section_offset)); section_limit=max(1,min(int(section_limit),200))
        with self._db() as db:
            row=db.execute('SELECT data FROM works WHERE id=?',(id,)).fetchone()
            if not row: raise ValueError('Unknown book.')
            w=json.loads(row['data'])
            w['sections']=[dict(r) for r in db.execute('SELECT s.id,s.title,(SELECT id FROM passages WHERE section_id=s.id AND boilerplate=0 ORDER BY ordinal LIMIT 1) passage_id,(SELECT count(*) FROM passages WHERE section_id=s.id AND boilerplate=0) count FROM sections s WHERE work_id=? ORDER BY ordinal LIMIT ? OFFSET ?',(id,section_limit,section_offset))]
            w['sections_total']=db.execute('SELECT count(*) FROM sections WHERE work_id=?',(id,)).fetchone()[0]
            w['next_section_offset']=section_offset+section_limit if section_offset+section_limit<w['sections_total'] else None
            w['previous_section_offset']=max(0,section_offset-section_limit) if section_offset else None
        from .bookshare_links import work_bookshare_reader_url
        if reader_url:=work_bookshare_reader_url(w):
            w['bookshare_reader_url']=reader_url
        from .ai_permissions import unavailable_permission, work_permission
        from .semantic_library import source_coverage
        try:
            w['ai_processing_permission']=work_permission(self,id)
        except (OSError, ValueError):
            w['ai_processing_permission']=unavailable_permission()
        if w['ai_processing_permission'].get('unavailable'):
            w['semantic_coverage']=None
        else:
            try:
                cov_entries=source_coverage(self,work_ids=[id])['sources']
                w['semantic_coverage']=cov_entries[0] if cov_entries else None
            except (OSError, ValueError):
                w['semantic_coverage']=None
        return w

    def _filter_work(self,w,filters):
        for k,v in (filters or {}).items():
            if not v: continue
            if k=='book' and v!=w['id'] and norm(v) not in norm(w['title']): return False
            if k=='author' and norm(v) not in norm(w['author']): return False
            if k in ('subject','form') and norm(v) not in [norm(t) for t in w.get('profile',{}).get(k+'s',[])]: return False
        return True

    def scripture_passage(
        self,
        reference,
        *,
        book=None,
        work_id=None,
        limit=100,
        source_kind=None,
        text_type=None,
        resolution_kind=None,
    ):
        """Return explicit and contextual indexed Scripture references covering ``reference``, grouped by book."""
        with self._db() as db:
            return exact_index.query_scripture_refs(
                db,
                reference,
                book=book,
                work_id=work_id,
                limit=limit,
                source_kind=source_kind,
                text_type=text_type,
                resolution_kind=resolution_kind,
                lib=self,
            )

    def _hit(self,row,w):
        data=json.loads(row['data']); text=row['text']
        return {'id':row['id'],'work_id':row['work_id'],'section_id':row['section_id'],'title':w['title'],'edition':w.get('metadata',{}).get('edition'),'attribution':row['attribution'],'attribution_scope':data.get('attribution_scope','section'),'location':data['location'][:2000],'text':text[:700]+('…' if len(text)>700 else ''),'reason':'Exact text match','limitations':data.get('limitations',[]),'source_paths':data['source_paths'],'heading':row['heading'][:500]+('…' if len(row['heading'])>500 else ''),'score':0,'text_type':data.get('text_type','unknown'),'text_types':data.get('text_types',[data.get('text_type','unknown')]),'text_type_status':data.get('text_type_status','unknown'),'segments':data.get('segments',[]),**({'notes':data['notes']} if 'notes' in data else {}),**({'ocr':data['ocr']} if 'ocr' in data else {})}

    def search(self,query,focus=None,mode=None,filters=None,limit=12,connections=5,engine=None,*,hybrid=None,rerank=None,reranker=None,reranker_model=None,rrf_k=None,rerank_top_n=None,_require_semantic=False,local_candidate=None,local_candidate_cache_dir=None):
        if mode is not None and mode not in ('focused','balanced','exploratory'): raise ValueError('Unknown search mode.')
        if not query.strip() or len(query)>1500: raise ValueError('Enter a query of 1–1500 characters.')
        if hybrid is not None and type(hybrid) is not bool: raise ValueError('Hybrid fusion option must be true or false.')
        if rerank is not None and type(rerank) is not bool: raise ValueError('Local rerank option must be true or false.')
        if local_candidate_cache_dir is not None and local_candidate is None:
            raise ValueError('Do not pass local_candidate_cache_dir without local_candidate.')
        if local_candidate is not None:
            if engine is not None:
                raise ValueError('Do not combine local_candidate with an explicit --exact or --engine option.')
            from .local_embeddings import _validate_cache_dir, get_candidate
            get_candidate(local_candidate)
            if local_candidate_cache_dir is not None:
                _validate_cache_dir(local_candidate_cache_dir)
        filters=filters or {}
        if any(k not in ('subject','form','book','author','scripture','text_type') for k in filters): raise ValueError('Unknown filter.')
        if filters.get('text_type'):
            from .passage_segments import validate_text_type
            validate_text_type(filters['text_type'])
        from .hybrid import fuse_and_rerank, hybrid_settings, provenance_dict, validate_rerank_top_n, validate_rrf_k
        from .rerank import MAX_RERANK_TEXT_CHARS, get_reranker, validate_rerank_query
        if hybrid is False and rerank is True:
            raise ValueError('Local reranking requires hybrid fusion; do not combine hybrid=False with rerank=True.')
        hybrid_cfg=hybrid_settings(self.state,root_path=self.root)
        if engine=='exact':
            hybrid_enabled=bool(hybrid is True or rerank is True)
            if hybrid is None and rerank is True:
                rerank_enabled=True
            else:
                rerank_enabled=(hybrid_cfg['rerank'] if rerank is None else rerank) if hybrid_enabled else False
        elif hybrid is False and rerank is None:
            hybrid_enabled=False
            rerank_enabled=False
        elif hybrid is None and rerank is True:
            hybrid_enabled=True
            rerank_enabled=True
        else:
            hybrid_enabled=hybrid_cfg['enabled'] if hybrid is None else hybrid
            rerank_enabled=(hybrid_cfg['rerank'] if rerank is None else rerank) if hybrid_enabled else False
        effective_reranker=reranker if reranker is not None else hybrid_cfg['reranker']
        if reranker_model is not None:
            effective_reranker_model=reranker_model
        elif reranker is None or (isinstance(reranker,str) and reranker==hybrid_cfg['reranker']):
            effective_reranker_model=hybrid_cfg['reranker_model']
        else:
            effective_reranker_model=None
        effective_rrf_k=validate_rrf_k(rrf_k) if rrf_k is not None else hybrid_cfg['rrf_k']
        effective_rerank_top_n=validate_rerank_top_n(rerank_top_n) if rerank_top_n is not None else hybrid_cfg['rerank_top_n']
        use_hybrid_pipeline=bool(hybrid_enabled)
        if reranker is not None or reranker_model is not None:
            resolved_reranker=get_reranker(effective_reranker,model=effective_reranker_model)
        elif rerank_enabled:
            resolved_reranker=get_reranker(effective_reranker,model=effective_reranker_model)
        else:
            resolved_reranker=None
        if rerank_enabled:
            validate_rerank_query(query)
        def _rerank_window(text,start,end):
            if len(text)<=MAX_RERANK_TEXT_CHARS: return text
            if isinstance(start,int) and isinstance(end,int) and 0<=start<=end<=len(text):
                center=(start+end)//2
                win_start=max(0,center-(MAX_RERANK_TEXT_CHARS//2))
                win_end=min(len(text),win_start+MAX_RERANK_TEXT_CHARS)
                win_start=max(0,win_end-MAX_RERANK_TEXT_CHARS)
                return text[win_start:win_end]
            return text[:MAX_RERANK_TEXT_CHARS]
        ts=list(dict.fromkeys(terms(query)))[:20]
        if not ts: ts=re.findall(r'\w+',norm(query))[:10]
        if not ts:
            if _require_semantic:
                raise ValueError('No searchable words for semantic hybrid search.')
            empty={'direct':[],'connections':[],'coverage':{},'warnings':[],'holdings_gap':'No searchable words.'}
            if use_hybrid_pipeline:
                empty['hybrid']={
                    'enabled':True,'hybrid_fusion':False,
                    'fusion':{'method':'rrf','rrf_k':effective_rrf_k,'exact_candidates':0,'semantic_candidates':0,'semantic_engines':[],'semantic_candidates_by_engine':{},'vocab_candidates':0,'fused_candidates':0,'latency_ms':0.0},
                    'rerank':{'enabled':bool(rerank_enabled),'backend':resolved_reranker.name if (rerank_enabled and resolved_reranker) else None,'model':resolved_reranker.model if (rerank_enabled and resolved_reranker) else None,'candidates_reranked':0,'top_n':effective_rerank_top_n,'latency_ms':0.0 if rerank_enabled else None,'local_only':True},
                    'ranked_ids':[],
                }
            return empty
        focusdata=next((f for f in self.focuses() if f['id']==focus),{})
        if focus and not focusdata: raise ValueError('Unknown focus: '+focus)
        mode=mode or focusdata.get('breadth','balanced')
        exact_ranked_ids=[]; direct_ids=set(); vocab_ranked_ids=[]; rerank_texts={}
        with self._db() as db:
            ws={r['id']:json.loads(r['data']) for r in db.execute('SELECT id,data FROM works')}
            eligibility=[k for k,w in ws.items() if self._filter_work(w,{k:v for k,v in filters.items() if k not in ('subject','form','author')})]
            section_profiles={}; work_facets={}
            for r in db.execute('SELECT target_id,work_id,facet,value FROM facets'):
                section_profiles.setdefault(r['target_id'],{}).setdefault(r['facet'],[]).append(r['value'])
                if r['work_id']:
                    work_facets.setdefault(r['work_id'],{}).setdefault(r['facet'],[]).append(r['value'])
            for key in ('subject','form'):
                if filters.get(key):
                    wanted=norm(filters[key])
                    eligibility=[
                        k for k in eligibility
                        if wanted in [norm(v) for v in ws[k].get('profile',{}).get(key+'s',[])]
                        or wanted in [norm(v) for v in work_facets.get(k,{}).get(key+'s',[])]
                    ]
            if filters.get('author'):
                wanted=norm(filters['author']);author_matches=set()
                for r in db.execute('SELECT DISTINCT work_id,attribution FROM passages'):
                    if wanted in norm(r['attribution']): author_matches.add(r['work_id'])
                eligibility=[k for k in eligibility if wanted in norm(ws[k]['author']) or any(wanted in norm(c.get('name','')) for c in ws[k].get('contributors',[])) or k in author_matches]
            if filters.get('scripture'):
                eligibility=[k for k in eligibility if self._covers(ws[k],filters['scripture'])]
            if filters.get('text_type'):
                tt=filters['text_type']
                if getattr(db,'is_sharded',False):
                    tt_works=set()
                    for wid,shard_db in db.iter_work_shards(eligibility):
                        if shard_db.execute(
                            "SELECT 1 FROM passages WHERE boilerplate=0 AND (COALESCE(json_extract(data,'$.text_type'),'unknown')=? OR EXISTS (SELECT 1 FROM json_each(data,'$.text_types') WHERE value=?)) LIMIT 1",
                            [tt,tt],
                        ).fetchone():
                            tt_works.add(wid)
                else:
                    tt_works={
                        r['work_id']
                        for r in db.execute(
                            "SELECT DISTINCT work_id FROM passages WHERE boilerplate=0 AND (COALESCE(json_extract(data,'$.text_type'),'unknown')=? OR EXISTS (SELECT 1 FROM json_each(data,'$.text_types') WHERE value=?))",
                            [tt,tt],
                        )
                    }
                eligibility=[k for k in eligibility if k in tt_works]
            exact=[]; candidates={}; connection_candidates={}; ranks=[]
            is_sharded=getattr(db,'is_sharded',False)
            if is_sharded:
                phrases=['"'+query.strip()[1:-1].replace('"','""')+'"'] if query.startswith('"') and query.endswith('"') else ['"'+t+'"' for t in ts]
                rows=db.search_passages_fts(
                    phrases,
                    eligible_works=eligibility if len(eligibility)!=len(ws) else None,
                    text_type=filters.get('text_type'),
                    subject=filters.get('subject'),
                    form=filters.get('form'),
                    limit=400,
                )
            else:
                sql='SELECT p.*,bm25(passage_fts,1,2,1) rank FROM passage_fts JOIN passages p ON p.rowid=passage_fts.rowid WHERE passage_fts MATCH ? AND p.boilerplate=0'
                facet_args=[]
                if filters.get('text_type'):
                    sql+=" AND (COALESCE(json_extract(p.data,'$.text_type'),'unknown')=? OR EXISTS (SELECT 1 FROM json_each(p.data,'$.text_types') WHERE value=?))"
                    facet_args.extend([filters['text_type'],filters['text_type']])
                for key in ('subject','form'):
                    if filters.get(key):
                        sql+=' AND EXISTS (SELECT 1 FROM facets f WHERE f.target_id IN (p.work_id,p.section_id) AND f.facet=? AND f.value=? COLLATE NOCASE)'
                        facet_args.extend([key+'s',filters[key]])
                if len(eligibility)!=len(ws):
                    sql+=' AND p.work_id IN ('+','.join('?'*len(eligibility))+')'
                condition= '"'+query.strip()[1:-1].replace('"','""')+'"' if query.startswith('"') and query.endswith('"') else ' OR '.join('"'+t+'"' for t in ts)
                rows=db.execute(sql+' ORDER BY rank LIMIT 400',[condition]+facet_args+(eligibility if len(eligibility)!=len(ws) else [])).fetchall()
            for i,r in enumerate(rows):
                w=ws[r['work_id']]
                if not self._current_files(json.loads(r['data']),w): continue
                if filters.get('author') and norm(filters['author']) not in norm(r['attribution']) and norm(filters['author']) not in norm(w['author']): continue
                hit=self._hit(r,w); token_set=set(terms(r['text']+' '+r['heading']+' '+r['attribution'])); matched=[t for t in ts if t in token_set]
                hit.update(excerpt_range(r['text'],[query.strip('\"')]+matched))
                hit['matched_terms']=matched; hit['score']=1/(60+i+1)
                is_direct=len(matched)>=max(1, int(len(ts)*0.6+0.5))
                # Incidental mentions and catalog mislabels cannot establish primary commentary coverage.
                ref=re.search(r'\b(Matthew|Mark|Luke|John)\s+(\d+)',query,re.I)
                if ref and not self._covers(w,ref.group(0),unknown_ok=True): is_direct=False; hit['limitations'].append('This volume does not provide primary commentary on the requested chapter; any mention is incidental.')
                body_matches=[t for t in matched if t in set(terms(r['text']))]
                hit['reason']=('Text contains '+', '.join(body_matches[:7]) if body_matches else 'Matched the indexed heading or credit; this excerpt does not contain the query wording.') if is_direct else 'Partial wording overlap; verify whether it supports the question.'
                (candidates if is_direct else connection_candidates)[r['id']]=hit
                if use_hybrid_pipeline:
                    exact_ranked_ids.append(r['id'])
                    rerank_texts[r['id']]=_rerank_window(r['text'],hit.get('excerpt_start'),hit.get('excerpt_end'))
                    if is_direct: direct_ids.add(r['id'])
            # Small vocabulary expansion provides transparent lateral leads even without embeddings.
            taxonomy=read_json(self.state/'taxonomy.json',TAXONOMY); related=[]
            for term in taxonomy['terms']:
                if any(norm(label) in norm(query) for label in [term['id'],term['label']]+term.get('aliases',[])):
                    for rel in term.get('related',[]):
                        target=next((x for x in taxonomy['terms'] if x['id']==rel),None)
                        if target: related.append((term['label'],target['label']))
            if related:
                if is_sharded:
                    rel_phrases=['"'+label.replace('"','""')+'"' for _,label in related[:6]]
                    rel_rows=db.search_passages_fts(
                        rel_phrases,
                        eligible_works=eligibility if len(eligibility)!=len(ws) else None,
                        text_type=filters.get('text_type'),
                        subject=filters.get('subject'),
                        form=filters.get('form'),
                        limit=100,
                    )
                else:
                    expr=' OR '.join('"'+label+'"' for _,label in related[:6])
                    rel_rows=db.execute(sql+' ORDER BY rank LIMIT 100',[expr]+facet_args+(eligibility if len(eligibility)!=len(ws) else []))
                for r in rel_rows:
                    if filters.get('author') and norm(filters['author']) not in norm(r['attribution']) and norm(filters['author']) not in norm(ws[r['work_id']]['author']): continue
                    if re.search(r'contributors|bibliograph|index|contents|copyright|acknowledg',r['heading'],re.I): continue
                    lines=[line for line in r['text'].splitlines() if line.strip()]
                    if len(lines)>4 and sum(bool(re.match(r'^\d+\.',line)) for line in lines)/len(lines)>.4: continue
                    if r['id'] in candidates or not self._current_files(json.loads(r['data']),ws[r['work_id']]): continue
                    if use_hybrid_pipeline:
                        vocab_ranked_ids.append(r['id'])
                        if r['id'] in connection_candidates: continue
                    hit=self._hit(r,ws[r['work_id']]); pair=next(((a,b) for a,b in related if norm(b) in norm(r['text'])),related[0]); hit['reason']=f'Vocabulary connection: {pair[0]} → {pair[1]}. This passage may supply another angle; it is not evidence of influence or direct support.'; hit.update(excerpt_range(r['text'],[pair[1]])); hit['score']=.009 + (1/(100+len(connection_candidates)))
                    if use_hybrid_pipeline:
                        rerank_texts[r['id']]=_rerank_window(r['text'],hit.get('excerpt_start'),hit.get('excerpt_end'))
                    connection_candidates[r['id']]=hit
        from .ai_permissions import is_external_semantic_engine, local_only_work_ids
        from .hybrid import merge_semantic_rankings
        from .local_embeddings import (
            capture_local_search_meta,
            local_candidate_coverage,
            parse_local_candidate_engine,
            restricted_local_settings,
            search_local_candidate,
        )
        from .public_config import is_semantic_approved, read_settings, validate_semantic_config
        from .semantic_library import (
            _current as semantic_current,
            _generation_work_ids as semantic_generation_work_ids,
            _validate_engine as validate_semantic_engine,
            capture_search_meta,
            source_coverage as semantic_source_coverage,
            status as semantic_status,
        )
        warnings=[]
        if local_candidate is not None and engine is not None:
            raise ValueError('Do not combine local_candidate with an explicit semantic engine.')
        semcoverage_unavailable=False
        if engine=='exact':
            if _require_semantic:
                raise ValueError('Exact-text search only; hybrid evaluation requires semantic search.')
            chosen=None
            restricted_cfg={'enabled':False,'candidate_id':None,'updated_at':None}
            permission_store_unavailable=False
            restricted_works=set()
            try:
                semcoverage=semantic_status(self)
                permission_store_unavailable=bool(semcoverage.get('permission_store_unavailable'))
                if permission_store_unavailable:
                    restricted_works=set(ws)
                else:
                    try:
                        restricted_works=local_only_work_ids(self)
                    except (OSError,ValueError):
                        restricted_works=set(ws)
                        permission_store_unavailable=True
            except (OSError,ValueError) as exc:
                semcoverage_unavailable=True
                semcoverage={'state':'error','error':str(exc),'enabled':False,'engine':None,'coverage_books':0,'total_books':len(eligibility),'engines_used':[]}
                warnings.append(f'Semantic coverage metadata unavailable ({exc}); exact-text search remains active.')
        else:
            semcoverage=semantic_status(self)
            cfg_all=read_settings(self.state)
            if 'semantic' in cfg_all and not isinstance(cfg_all['semantic'],dict):
                raise ValueError('Library semantic configuration must be a JSON object.')
            settings=validate_semantic_config(cfg_all.get('semantic',{}))
            chosen=validate_semantic_engine(settings.get('engine')) if is_semantic_approved(settings) else None
            if engine not in (None,'exact','local','openai') and engine!=chosen:
                raise ValueError('Unknown semantic engine.')
            restricted_cfg=restricted_local_settings(self.state)
            permission_store_unavailable=bool(semcoverage.get('permission_store_unavailable'))
            if permission_store_unavailable:
                restricted_works=set(ws)
            else:
                try:
                    restricted_works=local_only_work_ids(self)
                except (OSError,ValueError):
                    restricted_works=set(ws)
                    permission_store_unavailable=True
        use_full=bool(chosen and engine in (None,chosen)) and local_candidate is None
        use_restricted_local=bool(
            local_candidate is None
            and engine is None
            and restricted_cfg['enabled']
            and restricted_cfg['candidate_id']
            and (chosen is None or is_external_semantic_engine(chosen))
        )
        def _apply_scoped_cov(base_cov):
            if len(eligibility)==len(ws):
                return base_cov
            scoped_cov=semantic_source_coverage(
                self,
                work_ids=eligibility,
                restricted_works=restricted_works,
                permission_store_unavailable=permission_store_unavailable,
            )
            base_is_ext=is_external_semantic_engine(base_cov.get('engine'))
            scoped_total=scoped_cov['total_books']
            scoped_local_only=scoped_cov['local_only_books']
            scoped_eligible=max(0,scoped_total-scoped_local_only) if base_is_ext else scoped_total
            scoped_primary_cov=scoped_cov['provider_covered_books'] if base_is_ext else scoped_cov['local_covered_books']
            scoped_eligible_unindexed=max(0,scoped_eligible-scoped_primary_cov)
            scoped_skipped=scoped_local_only if base_is_ext else 0
            return {
                **base_cov,
                'coverage_books':scoped_primary_cov,
                'total_books':scoped_total,
                'eligible_books':scoped_eligible,
                'eligible_unindexed_books':scoped_eligible_unindexed,
                'local_only_skipped_books':scoped_skipped,
                'provider_covered_books':scoped_cov['provider_covered_books'],
                'local_covered_books':scoped_cov['local_covered_books'],
                'total_semantic_covered_books':scoped_cov['total_semantic_covered_books'],
                'local_only_books':scoped_local_only,
                'local_only_covered_books':scoped_cov['local_only_covered_books'],
                'local_only_uncovered_books':scoped_cov['local_only_uncovered_books'],
                'restricted_local':scoped_cov['restricted_local'],
                'sources':scoped_cov['sources'],
                'by_engine':scoped_cov['by_engine'],
            }
        engine_ranked_ids={}; new_semantic_hits={}; engines_used=[]
        semantic_active=False
        def _ingest_engine_hits(eng_name,raw_results):
            seen_engine=set(); ranked_for_engine=[]
            for result in raw_results:
                pid=result['passage_id']
                if pid in seen_engine: continue
                seen_engine.add(pid)
                if pid in candidates or pid in connection_candidates or pid in new_semantic_hits:
                    target_hit=candidates.get(pid) or connection_candidates.get(pid) or new_semantic_hits[pid]
                    if 'char_start' in result and 'semantic_window' not in target_hit:
                        target_hit['semantic_window']={key:result[key] for key in ('window_id','char_start','char_end')}
                    ranked_for_engine.append(pid)
                else:
                    offset=max(0,int(result.get('char_start',0))-180)
                    max_chars=max(500,min(20000,int(result.get('char_end',20000))-offset+180))
                    try: hit=self.read(pid,context=0,offset=offset,max_chars=max_chars)['passage']
                    except ValueError: continue
                    if hit['work_id'] not in eligibility: continue
                    if filters.get('text_type') and filters['text_type'] not in [hit.get('text_type','unknown'),*hit.get('text_types',[])]:continue
                    if filters.get('author') and norm(filters['author']) not in norm(hit['attribution']) and norm(filters['author']) not in norm(ws[hit['work_id']]['author']): continue
                    profile={**ws[hit['work_id']].get('profile',{}),**section_profiles.get(hit['section_id'],{})}
                    if any(filters.get(k) and norm(filters[k]) not in [norm(v) for v in profile.get(k+'s',[])] for k in ('subject','form')): continue
                    raw_text=hit['text']
                    sample=excerpt_range(raw_text,ts);hit.update(sample)
                    if use_hybrid_pipeline:
                        if 'char_start' in result:
                            sem_rel_start=max(0,int(result['char_start'])-offset)
                            sem_rel_end=min(len(raw_text),max(sem_rel_start,int(result.get('char_end',offset+len(raw_text)))-offset))
                            rerank_texts[pid]=_rerank_window(raw_text,sem_rel_start,sem_rel_end)
                        else:
                            rerank_texts[pid]=_rerank_window(raw_text,sample.get('excerpt_start'),sample.get('excerpt_end'))
                    hit['excerpt_start']+=offset;hit['excerpt_end']+=offset
                    hit['read_offset']=offset
                    if 'char_start' in result:
                        hit['semantic_window']={key:result[key] for key in ('window_id','char_start','char_end')}
                    new_semantic_hits.setdefault(pid,hit)
                    if use_hybrid_pipeline:
                        connection_candidates.setdefault(pid,hit)
                    ranked_for_engine.append(pid)
            engine_ranked_ids[eng_name]=ranked_for_engine
            engines_used.append(eng_name)
        if local_candidate is not None:
            semcoverage={'candidate_id':local_candidate,'state':'error','local_only':True}
            try:
                cand_eng=f'local:{local_candidate}'
                cand_cov=local_candidate_coverage(self,local_candidate,work_ids=sorted(eligibility) if len(eligibility)!=len(ws) else None)
                per_src=semantic_source_coverage(
                    self,
                    work_ids=eligibility,
                    local_candidate_override=local_candidate,
                    restricted_works=restricted_works,
                    permission_store_unavailable=permission_store_unavailable,
                )
                semcoverage={
                    **cand_cov,
                    'total_books':per_src['total_books'],
                    'provider_covered_books':per_src['provider_covered_books'],
                    'local_covered_books':per_src['local_covered_books'],
                    'total_semantic_covered_books':per_src['total_semantic_covered_books'],
                    'local_only_books':per_src['local_only_books'],
                    'local_only_covered_books':per_src['local_only_covered_books'],
                    'local_only_uncovered_books':per_src['local_only_uncovered_books'],
                    'by_engine':per_src['by_engine'],
                    'sources':per_src['sources'],
                }
                if cand_cov.get('state')=='pending_update':warnings.append(f'Local embedding candidate "{local_candidate}" has pending changes; exact search includes the current text index. Stale semantic candidates are excluded.')
                cand_works=set(cand_cov.get('work_ids') or [])
                indexed_elig=[wid for wid in eligibility if wid in cand_works]
                if cand_cov.get('state') in ('not_built','error') and (eligibility or _require_semantic):
                    search_local_candidate(
                        self,
                        query,
                        candidate_id=local_candidate,
                        limit=60,
                        cache_dir=local_candidate_cache_dir,
                        work_ids=sorted(eligibility) if eligibility else None,
                    )
                elif indexed_elig:
                    with capture_local_search_meta() as local_meta:
                        raw_results=search_local_candidate(
                            self,
                            query,
                            candidate_id=local_candidate,
                            limit=60,
                            cache_dir=local_candidate_cache_dir,
                            work_ids=sorted(indexed_elig),
                        )
                    local_skipped=bool(
                        local_meta.get('skipped')
                        or (not local_meta.get('executed') and not raw_results)
                        or int(local_meta.get('usable_works') or 0)<=0
                    )
                    if local_skipped:
                        semantic_active=False
                        if _require_semantic:
                            raise ValueError(f'Local embedding candidate "{local_candidate}" has no usable up-to-date indexed works; hybrid evaluation requires active semantic coverage.')
                        if use_hybrid_pipeline:
                            warnings.append(f'Hybrid semantic fusion skipped because local embedding candidate "{local_candidate}" has no usable up-to-date indexed works; exact search remains active.')
                    else:
                        _ingest_engine_hits(cand_eng,raw_results)
                        semantic_active=True
                elif use_hybrid_pipeline:
                    warnings.append(f'Hybrid semantic fusion skipped because local embedding candidate "{local_candidate}" has no usable up-to-date indexed works; exact search remains active.')
                if _require_semantic and not semantic_active:
                    raise ValueError(f'Local embedding candidate "{local_candidate}" does not cover any works in this search scope.')
                semcoverage={**semcoverage,'engines_used':list(engines_used)}
            except Exception as exc:
                if _require_semantic: raise
                warnings.append('Semantic search unavailable; exact search remains active: '+str(exc))
        elif use_full or use_restricted_local:
            semcoverage=_apply_scoped_cov(semcoverage)
            warned_uncovered_restricted=False
            primary_skip_reason=None
            if use_full:
                primary_is_ext=is_external_semantic_engine(chosen)
                eligible_external=[wid for wid in eligibility if wid not in restricted_works]
                eligible_primary=eligible_external if primary_is_ext else list(eligibility)
                if primary_is_ext and permission_store_unavailable:
                    if _require_semantic and not use_restricted_local:
                        raise ValueError('Semantic search was skipped because source AI permissions could not be verified.')
                    warnings.append('Semantic search unavailable; exact search remains active: source AI permissions could not be verified.')
                elif not eligible_primary:
                    if primary_is_ext and eligibility:
                        primary_skip_reason='all_indexed_works_restricted'
                elif eligible_primary:
                    try:
                        primary_cand_id=parse_local_candidate_engine(chosen)
                        query_primary_works=None
                        run_primary=True
                        if primary_cand_id is not None:
                            pcov_now=local_candidate_coverage(self,primary_cand_id,work_ids=sorted(eligible_primary) if len(eligibility)!=len(ws) else None)
                            if pcov_now.get('state') in ('ready','pending_update'):
                                pcov_works=set(pcov_now.get('work_ids') or [])
                                indexed_primary=[wid for wid in eligible_primary if wid in pcov_works]
                                if not indexed_primary:
                                    run_primary=False
                                    if semcoverage.get('pending'):warnings.append('Semantic indexing has pending changes; exact search includes the current text index. Stale semantic candidates are excluded.')
                                elif len(eligibility)!=len(ws):
                                    query_primary_works=indexed_primary
                            elif len(eligibility)!=len(ws):
                                query_primary_works=eligible_primary
                        else:
                            active_primary=semantic_current(self)
                            active_primary_works=(
                                semantic_generation_work_ids(active_primary,allow_empty=not bool(active_primary.get('windows')))
                                if active_primary.get('engine')==chosen
                                else None
                            )
                            if active_primary_works is not None:
                                indexed_primary=[wid for wid in eligible_primary if wid in active_primary_works]
                                if not indexed_primary:
                                    run_primary=False
                                    if semcoverage.get('pending'):warnings.append('Semantic indexing has pending changes; exact search includes the current text index. Stale semantic candidates are excluded.')
                                elif len(eligibility)!=len(ws):
                                    query_primary_works=indexed_primary
                            elif len(eligibility)!=len(ws):
                                query_primary_works=eligible_primary
                        if run_primary:
                            from .semantic_library import search as semantic_search
                            with capture_search_meta() as sem_meta:
                                raw_results=(
                                    semantic_search(self,query,limit=60,work_ids=query_primary_works)
                                    if query_primary_works is not None
                                    else semantic_search(self,query,limit=60)
                                )
                            if semcoverage.get('pending'):warnings.append('Semantic indexing has pending changes; exact search includes the current text index. Stale semantic candidates are excluded.')
                            primary_skip_reason=sem_meta.get('skip_reason')
                            primary_skipped=bool(
                                sem_meta.get('skipped')
                                or (primary_is_ext and permission_store_unavailable)
                                or (not sem_meta.get('executed') and not raw_results and int(semcoverage.get('coverage_books') or 0)<=0)
                            )
                            if not primary_skipped:
                                _ingest_engine_hits(chosen,raw_results)
                                semantic_active=True
                    except Exception as exc:
                        if _require_semantic: raise
                        warnings.append('Semantic search unavailable; exact search remains active: '+str(exc))
                if primary_is_ext:
                    uncovered_r=semcoverage.get('local_only_uncovered_books',0)
                    covered_r=semcoverage.get('local_only_covered_books',0)
                    skipped=semcoverage.get('local_only_books',0) if len(eligibility)!=len(ws) else semcoverage.get('local_only_skipped_books',0)
                    if covered_r==0 and skipped>0 and not use_restricted_local:
                        warnings.append(
                            f"{skipped} local-only {'source is' if skipped==1 else 'sources are'} excluded from "
                            "external semantic search; exact search covers local-only files that are present and unchanged."
                        )
                        warned_uncovered_restricted=True
                    elif uncovered_r>0:
                        warnings.append(f"{uncovered_r} local-only {'source is' if uncovered_r==1 else 'sources are'} not yet covered by on-device local semantic search; exact search covers {'it' if uncovered_r==1 else 'them'} locally.")
                        warned_uncovered_restricted=True
            if use_restricted_local:
                eligible_restricted=sorted(wid for wid in eligibility if wid in restricted_works)
                rcid=restricted_cfg['candidate_id']
                rcand_eng=f'local:{rcid}'
                if permission_store_unavailable:
                    warnings.append(f'On-device local semantic search ({rcand_eng}) skipped because source AI permissions could not be verified; exact search remains active.')
                elif eligible_restricted:
                    r_info=semcoverage.get('restricted_local',{})
                    if r_info.get('state')=='error':
                        if _require_semantic and not semantic_active:
                            raise ValueError(r_info.get('error') or f'On-device local semantic index "{rcid}" is unreadable or corrupt.')
                        warnings.append(f'On-device local semantic index "{rcid}" for local-only sources is unreadable or corrupt; exact search covers them locally.')
                    elif r_info.get('state')=='not_built':
                        if _require_semantic and not semantic_active:
                            raise ValueError(f'On-device local semantic index "{rcid}" for local-only sources has not been built yet.')
                        if not warned_uncovered_restricted:
                            warnings.append(f'On-device local semantic index "{rcid}" for local-only sources has not been built yet; exact search covers them locally.')
                    else:
                        try:
                            rcov_now=local_candidate_coverage(self,rcid,work_ids=eligible_restricted)
                            indexed_restricted=[wid for wid in eligible_restricted if wid in set(rcov_now.get('work_ids') or [])]
                            if not indexed_restricted:
                                if not warned_uncovered_restricted:
                                    warnings.append(f'On-device local semantic index "{rcid}" does not yet cover the local-only sources in this search scope; exact search covers them locally.')
                            else:
                                with capture_local_search_meta() as r_meta:
                                    raw_local=search_local_candidate(self,query,candidate_id=rcid,limit=60,work_ids=indexed_restricted)
                                if r_info.get('state')=='pending_update':
                                    warnings.append(f'On-device local semantic index "{rcid}" for local-only sources has pending changes; exact search includes the current text index.')
                                r_skipped=bool(
                                    r_meta.get('skipped')
                                    or (not r_meta.get('executed') and not raw_local)
                                    or int(r_meta.get('usable_works') or 0)<=0
                                )
                                if not r_skipped:
                                    _ingest_engine_hits(rcand_eng,raw_local)
                                    semantic_active=True
                        except Exception as exc:
                            if _require_semantic and not semantic_active:
                                raise
                            warnings.append(f'On-device local semantic search ({rcand_eng}) unavailable for local-only sources; exact search remains active: '+str(exc))
            if not use_full and use_restricted_local and not engines_used and not warnings:
                if _require_semantic:
                    raise ValueError('Exact-text search across the library. No full-library semantic engine is configured and no local-only sources matched this search scope.')
                warnings.append('Exact-text search across the library. No full-library semantic engine is configured and no local-only sources matched this search scope.')
            if not semantic_active:
                if _require_semantic:
                    if permission_store_unavailable:
                        raise ValueError('Semantic search was skipped because source AI permissions could not be verified.')
                    if primary_skip_reason=='all_indexed_works_restricted':
                        raise ValueError('Semantic search was skipped because all indexed books are local-only; hybrid evaluation requires eligible semantic coverage.')
                    raise ValueError('Semantic search did not cover any works in this search scope; exact search remains available.')
                if use_hybrid_pipeline and not any('Hybrid semantic fusion skipped' in w for w in warnings):
                    warnings.append('Hybrid semantic fusion skipped because no eligible books are currently indexed for semantic search; exact search remains active.')
            semcoverage={**semcoverage,'engines_used':list(engines_used)}
        elif engine in ('local','openai'):
            try:
                from .semantic import semantic_search
                raw_results=semantic_search(self,query,engine,limit=60)
                semcoverage=read_json(self.state/'pilot/manifest.json',{})
                semcoverage={'scope':'frozen pilot only','coverage_books':len(semcoverage.get('work_ids',[])),'engine':engine,'engines_used':[engine]}
                warnings.append('This requested comparison engine searches only the frozen pilot subset.')
                _ingest_engine_hits(engine,raw_results)
                semantic_active=True
            except Exception as exc:
                if _require_semantic: raise
                warnings.append('Semantic search unavailable; exact search remains active: '+str(exc))
        elif engine=='exact':
            if _require_semantic: raise ValueError('Exact-text search only; hybrid evaluation requires semantic search.')
            if semcoverage_unavailable:
                semcoverage={**semcoverage,'engines_used':[]}
            else:
                try:
                    semcoverage={**_apply_scoped_cov(semcoverage),'engines_used':[]}
                except (OSError,ValueError) as exc:
                    semcoverage={'state':'error','error':str(exc),'enabled':False,'engine':None,'coverage_books':0,'total_books':len(eligibility),'engines_used':[]}
                    warnings.append(f'Semantic coverage metadata unavailable ({exc}); exact-text search remains active.')
            warnings.append('Exact-text search only; this query was processed locally.')
            if use_hybrid_pipeline:
                warnings.append('Hybrid semantic fusion skipped in exact-only mode; this query was processed locally.')
        else:
            if _require_semantic: raise ValueError('Exact-text search across the library. No full-library semantic engine is configured.')
            semcoverage={**_apply_scoped_cov(semcoverage),'engines_used':[]}
            warnings.append('Exact-text search across the library. No full-library semantic engine is configured.')
        if _require_semantic and not semantic_active:
            raise ValueError('Semantic search did not run; hybrid evaluation requires an active semantic engine.')
        if not use_hybrid_pipeline and engine_ranked_ids:
            merged_semantic=merge_semantic_rankings(engine_ranked_ids,rrf_k=60)
            for item in merged_semantic:
                pid=item['passage_id']
                eng_name=item['semantic_engine']
                eng_rank=item['semantic_rank']
                rrf_add=item['rrf_score']
                if pid in candidates:
                    candidates[pid]['score']+=rrf_add
                    candidates[pid]['semantic_engine']=eng_name
                    candidates[pid]['semantic_rank']=eng_rank
                    candidates[pid]['reason']+=f'; also retrieved by semantic search ({eng_name}, reciprocal-rank fusion).'
                elif pid in new_semantic_hits:
                    hit=new_semantic_hits[pid]
                    overlap=[term for term in ts if term in set(terms(hit['text']+' '+hit.get('heading','')))]
                    hit['score']=rrf_add
                    hit['semantic_engine']=eng_name
                    hit['semantic_rank']=eng_rank
                    hit['reason']=('Possible connection sharing language about '+', '.join(overlap[:5])+'. ' if overlap else 'Possible conceptual connection suggested by semantic search. ')+'Read the argument before treating it as support.'
                    connection_candidates[pid]=hit
                elif pid in connection_candidates:
                    connection_candidates[pid]['score']+=rrf_add
                    connection_candidates[pid]['semantic_engine']=eng_name
                    connection_candidates[pid]['semantic_rank']=eng_rank
                    connection_candidates[pid]['reason']+=f' Also retrieved by semantic search ({eng_name}, reciprocal-rank fusion).'
        used=collections.Counter(e.get('work_id') for e in self.usage(500) if e.get('kind') in ('used','selected'))
        def preference_delta(hit):
            w=ws[hit['work_id']]; profile={k:list(set(v+section_profiles.get(hit['section_id'],{}).get(k,[]))) for k,v in w.get('profile',{}).items()}
            for k,v in section_profiles.get(hit['section_id'],{}).items(): profile.setdefault(k,v)
            boost=sum(t in profile.get('subjects',[]) for t in focusdata.get('subjects',[]))*0.002 +sum(t in profile.get('forms',[]) for t in focusdata.get('forms',[]))*.001
            if hit['work_id'] in focusdata.get('books',[]): boost+=.005
            return boost-(min(used[hit['work_id']],5)*.0001 if mode=='exploratory' else 0)
        def score(hit):
            reference_heading=bool(re.fullmatch(r'(?:Table of )?Contents|List of (?:Figures|Illustrations|Tables)|Contributors|Bibliography|Index|Loans|Credits|Acknowledgments',hit.get('heading',''),re.I))
            # Weak ebook markup can leave real chapter prose under a lingering
            # Contents heading. Never demote long prose solely for that label.
            coarse_contents=bool(re.fullmatch(r'(?:Table of )?Contents',hit.get('heading',''),re.I)) and any(len(line)>250 for line in hit['text'].splitlines())
            reference_penalty=.008 if reference_heading and not coarse_contents else 0
            return hit['score']+preference_delta(hit)-reference_penalty
        def grouped(pool,n,connection=False):
            result=[]; counts=collections.Counter(); max_per=n if filters.get('book') else (1 if mode=='exploratory' or connection else 2)
            for hit in sorted(pool.values(),key=score,reverse=True):
                # Repeated volumes in a large reference series should not crowd out other voices.
                group='feasting-word' if hit['title'].startswith('Feasting on the Word') else ('feasting-gospels' if hit['title'].startswith('Feasting on the Gospels') else hit['work_id'])
                if counts[group]>=max_per: continue
                hit['score']=round(score(hit),6); result.append(hit); counts[group]+=1
                if len(result)>=n: break
            return result
        hybrid_meta=None
        if use_hybrid_pipeline:
            all_hits={**connection_candidates,**candidates}
            candidate_lookup={
                pid:{
                    'title':hit.get('title',''),
                    'heading':hit.get('heading',''),
                    'attribution':hit.get('attribution',''),
                    'text':hit.get('text',''),
                    'rerank_text':rerank_texts.get(pid,hit.get('text','')),
                }
                for pid,hit in all_hits.items()
            }
            fusion_result=fuse_and_rerank(
                query,
                exact_ranked_ids,
                direct_ids=direct_ids,
                candidate_lookup=candidate_lookup,
                vocab_ids=vocab_ranked_ids,
                semantic_lists=engine_ranked_ids,
                rrf_k=effective_rrf_k,
                rerank=rerank_enabled,
                reranker=resolved_reranker if rerank_enabled else None,
                rerank_top_n=effective_rerank_top_n,
            )
            direct_ordered=[]; conn_ordered=[]
            for fc in fusion_result.candidates:
                hit=all_hits[fc.passage_id]
                hit['match_kind']=fc.match_kind
                hit['fusion']=provenance_dict(fc,rrf_k=fusion_result.rrf_k)
                if fc.semantic_engine is not None:
                    hit['semantic_engine']=fc.semantic_engine
                    hit['semantic_rank']=fc.semantic_rank
                if fc.match_kind=='direct':
                    if 'semantic' in fc.sources:
                        eng_note=f' ({fc.semantic_engine}, rank fusion)' if fc.semantic_engine else ' (rank fusion)'
                        hit['reason']+=f'; also retrieved by semantic search{eng_note}.'
                    if fc.rerank_rank is not None:
                        hit['reason']+=' Locally reranked.'
                    hit['score']=round(fc.rerank_score,6) if fc.rerank_score is not None else round(fc.rrf_score,6)
                    direct_ordered.append((fc,hit))
                else:
                    if 'semantic' in fc.sources and 'exact_partial' in fc.sources:
                        hit['reason']='Partial wording overlap and possible semantic connection (rank fusion; not a direct text match). Verify whether it supports the question.'
                    elif 'semantic' in fc.sources:
                        overlap=[term for term in ts if term in set(terms(rerank_texts.get(fc.passage_id,hit['text'])+' '+hit.get('heading','')))]
                        hit['reason']=('Possible connection sharing language about '+', '.join(overlap[:5])+' (rank fusion; not a direct text match). ' if overlap else 'Possible conceptual connection suggested by semantic search (rank fusion; not a direct text match). ')+'Read the argument before treating it as support.'
                    if fc.rerank_rank is not None:
                        hit['reason']+=' Locally reranked.'
                    hit['score']=round(fc.rerank_score,6) if fc.rerank_score is not None else round(fc.rrf_score,6)
                    conn_ordered.append((fc,hit))
            def grouped_hybrid(ordered_pairs,n,connection=False):
                if n<=0: return []
                result=[]; counts=collections.Counter(); max_per=n if filters.get('book') else (1 if mode=='exploratory' or connection else 2)
                rerank_pref_scores={}
                if not rerank_enabled:
                    # Apply gentle focus preference and reference-heading demotion on RRF scores only.
                    ordered_pairs=sorted(ordered_pairs,key=lambda pair: (score(pair[1]), -pair[0].fused_rank),reverse=True)
                elif ordered_pairs and any(preference_delta(pair[1])!=0.0 for pair in ordered_pairs):
                    # Preserve focus preferences and exploratory recent-usage diversity on a
                    # rank-based scale (never comparing raw neural logits directly to RRF scores),
                    # while keeping raw rerank_rank/rerank_score provenance untouched in hit['fusion'].
                    ranked_entries=[]
                    for pos,(fc,hit) in enumerate(ordered_pairs,start=1):
                        adj=(1.0/(effective_rrf_k+pos))+preference_delta(hit)
                        rerank_pref_scores[fc.passage_id]=round(adj,6)
                        ranked_entries.append((adj,-pos,fc,hit))
                    ranked_entries.sort(key=lambda item: (item[0],item[1]),reverse=True)
                    ordered_pairs=[(fc,hit) for _,_,fc,hit in ranked_entries]
                for fc,hit in ordered_pairs:
                    group='feasting-word' if hit['title'].startswith('Feasting on the Word') else ('feasting-gospels' if hit['title'].startswith('Feasting on the Gospels') else hit['work_id'])
                    if counts[group]>=max_per: continue
                    if not rerank_enabled:
                        hit['score']=round(score(hit),6)
                    elif fc.passage_id in rerank_pref_scores:
                        hit['score']=rerank_pref_scores[fc.passage_id]
                    result.append(hit); counts[group]+=1
                    if len(result)>=n: break
                return result
            direct=grouped_hybrid(direct_ordered,max(1,min(limit,30)))
            indirect=grouped_hybrid(conn_ordered,max(0,min(connections,10)),connection=True) if connections>0 else []
            ranked_cap=max(limit+connections,60)
            hybrid_meta={
                'enabled':True,
                'hybrid_fusion':bool(hybrid_enabled and semantic_active),
                'fusion':{
                    'method':'rrf',
                    'rrf_k':fusion_result.rrf_k,
                    'exact_candidates':fusion_result.exact_count,
                    'semantic_candidates':fusion_result.semantic_count,
                    'semantic_engines':list(fusion_result.semantic_engines),
                    'semantic_candidates_by_engine':dict(fusion_result.semantic_counts_by_engine),
                    'vocab_candidates':fusion_result.vocab_count,
                    'fused_candidates':len(fusion_result.candidates),
                    'latency_ms':fusion_result.fusion_ms,
                },
                'rerank':{
                    'enabled':fusion_result.rerank_enabled,
                    'backend':fusion_result.rerank_backend,
                    'model':fusion_result.rerank_model,
                    'candidates_reranked':fusion_result.reranked_count,
                    'top_n':fusion_result.rerank_top_n,
                    'latency_ms':fusion_result.rerank_ms,
                    'local_only':True,
                },
                'ranked_ids':[
                    {
                        'id':fc.passage_id,
                        'work_id':all_hits[fc.passage_id].get('work_id'),
                        'section_id':all_hits[fc.passage_id].get('section_id'),
                        'match_kind':fc.match_kind,
                        'exact_rank':fc.exact_rank,
                        'semantic_rank':fc.semantic_rank,
                        **({'semantic_engine':fc.semantic_engine} if fc.semantic_engine is not None else {}),
                        'fused_rank':fc.fused_rank,
                        'rerank_rank':fc.rerank_rank,
                        'rrf_score':fc.rrf_score,
                        'rerank_score':fc.rerank_score,
                        'sources':list(fc.sources),
                    }
                    for fc in fusion_result.candidates[:ranked_cap]
                ],
            }
        else:
            direct=grouped(candidates,max(1,min(limit,30))); indirect=grouped({k:v for k,v in connection_candidates.items() if k not in candidates},max(0,min(connections,10)),connection=True) if connections else []
        gap=None
        if not direct: gap='No direct passage matched this query in the currently indexed, available holdings. This is a holdings/search gap, not evidence that the subject has no literature.'
        if 'enneagram' in ts and not any('enneagram' in norm(w['title']) or 'enneagram' in w.get('profile',{}).get('subjects',[]) for w in ws.values()): gap='No dedicated Enneagram book is currently identified in this library. Any incidental mentions or formation-related connections are not substitutes for Enneagram holdings.'
        from .unit_reading import attach_search_targets
        payload={'query':query,'focus':focus,'mode':mode,'direct':direct,'connections':indirect,'coverage':{'exact_books':len(ws),'eligible_books':len(eligibility),'semantic':semcoverage},'warnings':warnings,'holdings_gap':gap}
        if hybrid_meta is not None:
            payload['hybrid']=hybrid_meta
        return attach_search_targets(self,payload)

    def _covers(self,w,reference,unknown_ok=False):
        title=w['title']; match=re.search(r'Feasting on the Gospels: (Matthew|Mark|Luke|John).*Chapters (\d+)[–-](\d+)',title,re.I)
        if match:
            # These source-verified ranges override a conflicting catalog label.
            # Match the whole reference so 1 John is not mistaken for John and
            # a range extending outside the volume is not approved by its start.
            ref=re.fullmatch(r'(Matthew|Mark|Luke|John)\s+(\d+)(?::(\d+))?(?:\s*[–-]\s*(\d+)(?::(\d+))?)?',reference.strip(),re.I)
            if not ref: return False
            first=int(ref[2]); last=int(ref[4]) if ref[4] and (not ref[3] or ref[5]) else first
            return norm(ref[1])==norm(match[1]) and int(match[2])<=first<=last<=int(match[3])
        coverage=w.get('coverage',[])
        if coverage:
            # Other books use explicit labels (or dictionary keys), without
            # inferring unrecorded chapter/verse ranges from substring matches.
            def label(value): return ' '.join(norm(value).replace('–','-').split())
            return any(isinstance(x,str) and label(reference)==label(x) for x in coverage)
        return unknown_ok

    def _current_files(self,data,w):
        # Stat only the handful of candidate files; stale/deleted text never appears as current evidence.
        lookup={f['id']:f for f in w['files']}
        for fid in data['file_ids']:
            f=lookup[fid]
            try: st=Path(f['path']).stat()
            except OSError: return False
            if st.st_size!=f.get('size') or st.st_mtime_ns!=f.get('mtime_ns'): return False
        return True

    @staticmethod
    def _reading_block(data,text=None,fragment=False,*,char_start=None,char_end=None):
        """A bounded public representation; the lossless block remains in the index."""
        b={k:data[k] for k in ('id','kind','file_id','path','locator','global_ordinal','attribution_scope','text_type','segment_id','passage_id','text_source') if k in data}
        if 'ocr' in data and isinstance(data['ocr'],dict):
            if fragment and char_start is not None and char_end is not None:
                from .pdf_ocr import slice_block_ocr
                b['ocr']=slice_block_ocr(data['ocr'],char_start,char_end)
            else:
                b['ocr']=copy.deepcopy(data['ocr'])
        b.update(text=data['text'] if text is None else text,location=str(data.get('location',''))[:2000],attribution=str(data.get('attribution',''))[:2000],selected=data.get('selected',False))
        b['heading_path']=[str(h)[:500] for h in data.get('heading_path',[])[:8]]
        for key in ('note_refs','image_refs','links'): b[key]=data.get(key,[])[:40]
        if not fragment and data.get('kind')=='table' and len(compact(data.get('cells',[])))<30000:
            b['cells']=data.get('cells',[])
        if fragment:
            b.update(fragment=True,source_kind=b.get('kind'))
            if b.get('kind') in ('heading','table'):b['kind']='paragraph'
        return b

    _DEFAULT_EXTERNAL_ALLOWED_PERMISSION = {
        'permission': 'external_allowed',
        'is_local_only': False,
        'reason': 'No source-specific local-only restriction is recorded.',
    }

    def _reading_ai_permission(self,work_id,work=None,*,include_default=True):
        unreadable={
            'permission':'local_only',
            'is_local_only':True,
            'allows_external_ai':False,
            'reason':'Source AI processing permissions could not be read; keeping cloud services disabled.',
        }
        if callable(getattr(self,'ai_permission',None)):
            try:
                perm=self.ai_permission(work_id)
            except (OSError,ValueError):
                return dict(unreadable)
            if isinstance(perm,dict):
                is_local=perm.get('is_local_only')
                perm_val=perm.get('permission')
                if is_local is True or perm_val=='local_only':
                    return perm
                if perm_val=='external_allowed' and (is_local is False or is_local is None):
                    if isinstance(work,dict) and work.get('local_only') is True:
                        return {'permission':'local_only','is_local_only':True,'allows_external_ai':False,'reason':'This source is marked local-only.'}
                    return perm
                return dict(unreadable)
            if perm is not None:
                return dict(unreadable)
        if isinstance(work,dict) and work.get('ai_processing_permission') is not None:
            return work['ai_processing_permission']
        if isinstance(work,dict) and work.get('local_only') is True:
            return {'permission':'local_only','is_local_only':True,'allows_external_ai':False,'reason':'This source is marked local-only.'}
        if include_default:
            return dict(self._DEFAULT_EXTERNAL_ALLOWED_PERMISSION)
        return None

    def _ensure_http_ai_permission(self,reading):
        if (
            isinstance(reading,dict)
            and isinstance(reading.get('work'),dict)
            and 'ai_processing_permission' not in reading['work']
        ):
            work=reading['work']
            work_id=work.get('id')
            if isinstance(work_id,str) and work_id:
                reading['work']['ai_processing_permission']=self._reading_ai_permission(work_id,work,include_default=True)
            else:
                reading['work']['ai_processing_permission']={
                    'permission':'local_only',
                    'is_local_only':True,
                    'allows_external_ai':False,
                    'reason':'Source AI processing permission could not be verified; keeping cloud services disabled.',
                }
        return reading

    def read(self,passage_id,context=3,offset=0,max_chars=20000):
        context=max(0,min(int(context),8));offset=int(offset);max_chars=max(500,min(int(max_chars),45000))
        if offset<0: raise ValueError('Reading offset must be nonnegative.')
        with self._db() as db:
            p=db.execute('SELECT * FROM passages WHERE id=?',(passage_id,)).fetchone()
            if not p:
                from .passage_history import historical_read
                return historical_read(self,passage_id,context=context,offset=offset,max_chars=max_chars)
            w=json.loads(db.execute('SELECT data FROM works WHERE id=?',(p['work_id'],)).fetchone()[0]);data=json.loads(p['data'])
            if not self._current_files(data,w): raise ValueError('Source file changed or disappeared; synchronize before reading this passage.')
            if offset>=len(p['text']) and offset: raise ValueError('Reading offset is beyond the passage.')
            nearby=db.execute('SELECT * FROM passages WHERE work_id=? AND ordinal BETWEEN ? AND ? ORDER BY ordinal',(p['work_id'],p['ordinal']-context,p['ordinal']+context)).fetchall()
            context_incomplete=any(not self._current_files(json.loads(r['data']),w) for r in nearby)
            nearby=[r for r in nearby if self._current_files(json.loads(r['data']),w)]
            allowed_files={fid for r in nearby for fid in json.loads(r['data'])['file_ids']}
            first=min(r['first_ordinal'] for r in nearby);last=max(r['last_ordinal'] for r in nearby)
            raw=[]
            for b in block_records.iter_blocks_in_range(db,p['work_id'],first-1,last+1,allowed_file_ids=allowed_files):
                if b.get('is_boilerplate'):continue
                if not first<=b['global_ordinal']<=last and not (b.get('image_refs') and not b['text'].strip()):continue
                b['selected']=p['first_ordinal']<=b['global_ordinal']<=p['last_ordinal'];raw.append(b)
            selected=[b for b in raw if b['selected'] and b['text'].strip()]
            cursor=0;end=min(len(p['text']),offset+max_chars);chosen=[]
            for b in selected:
                block_start=cursor;block_end=cursor+len(b['text']);cursor=block_end+2
                lo=max(offset,block_start);hi=min(end,block_end)
                if lo<hi:
                    if len(chosen)>=80:
                        end=block_start;break
                    fragment=lo>block_start or hi<block_end
                    part=self._reading_block(b,b['text'][lo-block_start:hi-block_start],fragment,char_start=lo-block_start,char_end=hi-block_start)
                    part['source_char_start']=lo-block_start;part['source_char_end']=hi-block_start
                    chosen.append(part)
                if block_end>=end:break
            # Surrounding text uses only the remaining character/block allowance. A
            # huge matched block is continued by offset instead of silently skipped.
            remaining=max_chars-(end-offset);before=[];after=[]
            earlier=[b for b in raw if b['global_ordinal']<p['first_ordinal']]
            later=[b for b in raw if b['global_ordinal']>p['last_ordinal']]
            before_budget=remaining//2 if earlier and later else remaining if earlier else 0
            def context_blocks(items,budget,reverse=False):
                out=[];consumed=0
                for b in (reversed(items) if reverse else items):
                    if len(chosen)+len(before)+len(out)>=80 or consumed>=budget:break
                    allowance=budget-consumed;text=b['text'];full_len=len(text)
                    c_start,c_end=0,full_len
                    if full_len>allowance:
                        if reverse:
                            c_start=full_len-allowance;text=text[c_start:]
                        else:
                            c_end=allowance;text=text[:c_end]
                    if not text:continue
                    out.append(self._reading_block(b,text,len(text)<full_len,char_start=c_start,char_end=c_end));consumed+=len(text)
                return list(reversed(out)) if reverse else out,consumed
            before,before_used=context_blocks(earlier,before_budget,True)
            after,after_used=context_blocks(later,remaining-before_used)
            blocks=before+chosen+after
            # Textless illustrations have no character offset, but must remain
            # reachable beside visible captions. Bound them by the displayed
            # source span, including an immediately adjacent image block.
            if blocks:
                low=min(b['global_ordinal'] for b in blocks);high=max(b['global_ordinal'] for b in blocks)
                images=[self._reading_block(b) for b in raw if b.get('image_refs') and not b['text'].strip() and low-1<=b['global_ordinal']<=high+1]
                blocks=sorted(blocks+images[:max(0,80-len(blocks))],key=lambda b:b['global_ordinal'])
            omitted_context=len(before)<len(earlier) or len(after)<len(later) or any(b.get('fragment') for b in before+after)
            section=json.loads(db.execute('SELECT data FROM sections WHERE id=?',(p['section_id'],)).fetchone()[0]);section['title']=section['title'][:500]
            prev=db.execute('SELECT id FROM passages WHERE work_id=? AND ordinal=?',(p['work_id'],p['ordinal']-1)).fetchone();nxt=db.execute('SELECT id FROM passages WHERE work_id=? AND ordinal=?',(p['work_id'],p['ordinal']+1)).fetchone()
            hit=self._hit(p,w);hit['text']=p['text'][offset:end];hit['reason']='Source passage'
            warnings=[]
            if context_incomplete:
                message='Surrounding context is incomplete because an adjacent source file changed or is missing. Run sync.'
                warnings.append(message);hit['limitations'].append(message)
            if offset or end<len(p['text']):warnings.append('This is a bounded fragment of the matched passage. Use continuation offsets to read the rest.')
            if omitted_context:warnings.append('Surrounding context reached the display limit; adjacent passages remain available.')
            from .pdf_ocr import summarize_blocks_ocr
            reading_ocr=summarize_blocks_ocr(blocks)
            if reading_ocr and reading_ocr['low_confidence']:
                if reading_ocr.get('low_confidence_text',bool(reading_ocr.get('low_confidence_block_count'))):
                    min_tc=reading_ocr.get('min_text_confidence',reading_ocr.get('min_confidence'))
                    tsuffix=f' (lowest confidence {int(round(min_tc*100))}%)' if isinstance(min_tc,(int,float)) and not isinstance(min_tc,bool) else ''
                    warnings.append(f'Displayed text contains low-confidence OCR{tsuffix}; verify flagged blocks against the original scanned PDF.')
                if reading_ocr.get('low_confidence_folio'):
                    min_fc=reading_ocr.get('min_folio_confidence')
                    fsuffix=f' (confidence {int(round(min_fc*100))}%)' if isinstance(min_fc,(int,float)) and not isinstance(min_fc,bool) else ''
                    warnings.append(f'A printed page folio on displayed pages came from low-confidence OCR{fsuffix}; verify the printed page against the original scanned PDF.')
            public_work={k:w[k] for k in ('id','edition_id','volume_id','title','author','contributors','profile','ai_processing_permission','local_only') if k in w}
            public_work['metadata']={k:w.get('metadata',{}).get(k) for k in ('edition','publication_year','publisher','isbn','source_url') if w.get('metadata',{}).get(k) is not None}
            from .bookshare_links import resolve_block_bookshare_reader_url, work_bookshare_reader_url
            book_reader_url=work_bookshare_reader_url(w)
            passage_reader_url=None
            if book_reader_url:
                public_work['bookshare_reader_url']=book_reader_url
                target_block=chosen[0] if chosen else (selected[0] if selected else (blocks[0] if blocks else None))
                passage_reader_url=resolve_block_bookshare_reader_url(db,self.state,w,target_block,raw)
                if passage_reader_url:
                    hit['bookshare_reader_url']=passage_reader_url
        perm=self._reading_ai_permission(w['id'],w,include_default=False)
        if perm is not None:
            public_work['ai_processing_permission']=perm
        return {'passage':hit,'blocks':blocks,'work':public_work,'section':section,'previous':prev[0] if prev else None,'next':nxt[0] if nxt else None,'context_limit':context,'truncated':end<len(p['text']) or offset>0 or omitted_context,'warnings':warnings,'offset':offset,'next_offset':end if end<len(p['text']) else None,'previous_offset':max(0,offset-max_chars) if offset else None,'passage_chars':len(p['text']),'max_chars':max_chars,**({'bookshare_reader_url':passage_reader_url} if passage_reader_url else {}),**({'ocr':reading_ocr} if reading_ocr else {})}

    def cite(self,passage_id,locator=None,segment_id=None,*,_include_warning_provenance=False):
        with self._db() as db:
            exists=db.execute('SELECT 1 FROM passages WHERE id=?',(passage_id,)).fetchone()
        if not exists:
            from .passage_history import historical_cite
            return historical_cite(self,passage_id,locator,segment_id,_include_warning_provenance=_include_warning_provenance)
        from .citations import cite_passage
        return cite_passage(self,passage_id,locator=locator,segment_id=segment_id,_include_warning_provenance=_include_warning_provenance)

    def section(self,section_id,work_id=None):
        from .unit_reading import section
        return section(self,section_id,work_id)

    def contents(self,work_id,offset=0,limit=100):
        from .unit_reading import contents
        return contents(self,work_id,offset,limit)

    def read_unit(self,unit_id,anchor=None,cursor=0,max_chars=200000,match=None,anchor_offset=0):
        from .unit_reading import read_unit
        return read_unit(self,unit_id,anchor,cursor,max_chars,match=match,anchor_offset=anchor_offset)

    def create_selection(self,unit_id,source_ranges,*,project_id=None,actor=None,producer='reading_room',provenance=None):
        from .unit_citations import create_selection
        return create_selection(self,unit_id,source_ranges,project_id=project_id,actor=actor,producer=producer,provenance=provenance)

    def selection(self,selection_id):
        from .unit_citations import selection
        return selection(self,selection_id)

    def resolve_selection_receipt(self,receipt):
        from .unit_citations import resolve_selection_receipt
        return resolve_selection_receipt(self,receipt)

    def cite_unit(self,unit_id,locator=None):
        from .unit_citations import cite_unit
        return cite_unit(self,unit_id,locator=locator)

    def cite_selection(self,selection_id,locator=None):
        from .unit_citations import cite_selection
        return cite_selection(self,selection_id,locator=locator)

    def unit_has_multiple_components(self,unit_id):
        from .unit_citations import unit_has_multiple_components
        return unit_has_multiple_components(self,unit_id)

    def selection_has_multiple_components(self,selection_id):
        from .unit_citations import selection_has_multiple_components
        return selection_has_multiple_components(self,selection_id)

    def export_csl_json(self,target_id,*,scope=None,locator=None,segment_id=None):
        from .zotero_export import export_csl_json
        return export_csl_json(self,target_id,scope=scope,locator=locator,segment_id=segment_id)

    def zotero_status(self,*,zotero_url=None):
        from .zotero_export import check_zotero_local,zotero_base_url
        return check_zotero_local(zotero_base_url(self,zotero_url))

    def send_to_zotero(self,target_id,*,scope=None,locator=None,segment_id=None,zotero_url=None):
        from .zotero_export import send_to_zotero
        return send_to_zotero(self,target_id,scope=scope,locator=locator,segment_id=segment_id,zotero_url=zotero_url)

    def record_target_usage(self,scope,target_id,event,*,actor=None,producer='reading_room'):
        from .unit_citations import record_target_usage
        return record_target_usage(self,scope,target_id,event,actor=actor,producer=producer)

    def record_page_witness(self,payload):
        from .page_witness import record_page_witness
        return record_page_witness(self,payload)

    def revoke_page_witness(self,witness_id,*,reason='',request_id=None,target_scope=None,target_id=None):
        from .page_witness import revoke_page_witness
        return revoke_page_witness(
            self,
            witness_id,
            reason=reason,
            request_id=request_id,
            target_scope=target_scope,
            target_id=target_id,
        )

    def page_witnesses(self,*,work_id=None,target_scope=None,target_id=None,include_revoked=False):
        from .page_witness import list_page_witnesses
        return list_page_witnesses(
            self,
            work_id=work_id,
            target_scope=target_scope,
            target_id=target_id,
            include_revoked=include_revoked,
        )

    def check_quotations(self,file_path=None,*,raw_bytes=None,text=None,fmt=None,filename='',project_id=None):
        from .quotation_check import check_quotations
        return check_quotations(
            self,
            file_path=file_path,
            raw_bytes=raw_bytes,
            text=text,
            fmt=fmt,
            filename=filename,
            project_id=project_id,
        )

    def quotation_acknowledgments(self,project_id,*,include_revoked=False):
        from .quotation_check import list_quotation_acknowledgments
        return list_quotation_acknowledgments(
            self,
            project_id,
            include_revoked=include_revoked,
        )

    def acknowledge_quotation_discrepancy(self,project_id,*,quote_text=None,quote_sha256=None,cited_locator=None,locator_sha256=None,issue_status,reason,draft_label='',source_work_id=None,source_passage_id=None,actor=None,producer='reading_room',request_id=None):
        from .quotation_check import acknowledge_quotation_discrepancy
        return acknowledge_quotation_discrepancy(
            self,
            project_id,
            quote_text=quote_text,
            quote_sha256=quote_sha256,
            cited_locator=cited_locator,
            locator_sha256=locator_sha256,
            issue_status=issue_status,
            reason=reason,
            draft_label=draft_label,
            source_work_id=source_work_id,
            source_passage_id=source_passage_id,
            actor=actor,
            producer=producer,
            request_id=request_id,
        )

    def revoke_quotation_acknowledgment(self,project_id,acknowledgment_id,*,reason='',actor=None,producer='reading_room',request_id=None):
        from .quotation_check import revoke_quotation_acknowledgment
        return revoke_quotation_acknowledgment(
            self,
            project_id,
            acknowledgment_id,
            reason=reason,
            actor=actor,
            producer=producer,
            request_id=request_id,
        )

    def check_footnotes(
        self,
        *,
        file_path=None,
        raw_bytes=None,
        text=None,
        fmt=None,
        filename='',
        project_id=None,
        quotation_report=None,
    ):
        from .footnote_check import check_footnotes
        return check_footnotes(
            self,
            file_path=file_path,
            raw_bytes=raw_bytes,
            text=text,
            fmt=fmt,
            filename=filename,
            project_id=project_id,
            quotation_report=quotation_report,
        )

    def studio_page_data(self, project_id):
        from .studio import studio_page_data
        return studio_page_data(self, project_id)

    def studio_latest_download(self):
        from .studio import find_latest_download_draft
        return find_latest_download_draft(self)

    def studio_check_quotations(
        self,
        project_id,
        *,
        draft_source='upload',
        raw_bytes=None,
        filename='',
        draft_format=None,
        download_filename=None,
        expected_mtime_ns=None,
        expected_size=None,
    ):
        from .studio import run_studio_quotation_check
        return run_studio_quotation_check(
            self,
            project_id,
            draft_source=draft_source,
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
            download_filename=download_filename,
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
        )

    def studio_save_draft_snapshot(
        self,
        project_id,
        *,
        draft_source='upload',
        raw_bytes=None,
        filename='',
        draft_format=None,
        download_filename=None,
        expected_mtime_ns=None,
        expected_size=None,
        note='',
        request_id=None,
        producer='reading_room_ui',
    ):
        from .studio import save_studio_draft_snapshot
        return save_studio_draft_snapshot(
            self,
            project_id,
            draft_source=draft_source,
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
            download_filename=download_filename,
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
            note=note,
            request_id=request_id,
            producer=producer,
        )

    def studio_proofread_draft(
        self,
        project_id,
        *,
        draft_source='upload',
        raw_bytes=None,
        filename='',
        draft_format=None,
        download_filename=None,
        expected_mtime_ns=None,
        expected_size=None,
        level='careful',
        note='',
        request_id=None,
        keychain=None,
        adapter=None,
        budget_gate=None,
        max_chunk_tokens=None,
    ):
        from .studio_proofread import run_studio_proofread_pass
        return run_studio_proofread_pass(
            self,
            project_id,
            draft_source=draft_source,
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
            download_filename=download_filename,
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
            level=level,
            note=note,
            request_id=request_id,
            keychain=keychain,
            adapter=adapter,
            budget_gate=budget_gate,
            max_chunk_tokens=max_chunk_tokens,
        )

    def studio_record_proofread_decision(
        self,
        project_id,
        *,
        pass_id,
        edit_id=None,
        comment_id=None,
        decision,
        note='',
        request_id=None,
        producer='reading_room_ui',
    ):
        from .studio_proofread import record_studio_proofread_decision
        return record_studio_proofread_decision(
            self,
            project_id,
            pass_id=pass_id,
            edit_id=edit_id,
            comment_id=comment_id,
            decision=decision,
            note=note,
            request_id=request_id,
            producer=producer,
        )

    def studio_reconcile_proofread(
        self,
        project_id,
        *,
        pass_id,
        draft_source='upload',
        raw_bytes=None,
        filename='',
        draft_format=None,
        download_filename=None,
        expected_mtime_ns=None,
        expected_size=None,
        request_id=None,
        producer='reading_room_ui',
    ):
        from .studio_proofread import reconcile_studio_proofread
        return reconcile_studio_proofread(
            self,
            project_id,
            pass_id=pass_id,
            draft_source=draft_source,
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
            download_filename=download_filename,
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
            request_id=request_id,
            producer=producer,
        )

    def studio_confirm_proofread(
        self,
        project_id,
        *,
        pass_id,
        decisions,
        note='',
        checked_draft_sha256=None,
        request_id=None,
        producer='reading_room_ui',
    ):
        from .studio_proofread import confirm_studio_proofread
        return confirm_studio_proofread(
            self,
            project_id,
            pass_id=pass_id,
            decisions=decisions,
            note=note,
            checked_draft_sha256=checked_draft_sha256,
            request_id=request_id,
            producer=producer,
        )

    def check_outgoing_text(
        self,
        file_path=None,
        *,
        raw_bytes=None,
        text=None,
        fmt=None,
        filename='',
        input_kind='text',
        project_id=None,
        record_events=False,
        request_id=None,
        producer='reading_room',
    ):
        from .outgoing_check import check_outgoing_text
        return check_outgoing_text(
            self,
            file_path=file_path,
            raw_bytes=raw_bytes,
            text=text,
            fmt=fmt,
            filename=filename,
            input_kind=input_kind,
            project_id=project_id,
            record_events=record_events,
            request_id=request_id,
            producer=producer,
        )

    def prepare_outgoing_text(
        self,
        file_path=None,
        *,
        raw_bytes=None,
        text=None,
        fmt=None,
        filename='',
        input_kind='text',
        decision=None,
        match_decisions=None,
        project_id=None,
        record_events=False,
        request_id=None,
        producer='reading_room',
    ):
        from .outgoing_check import prepare_outgoing_text
        return prepare_outgoing_text(
            self,
            file_path=file_path,
            raw_bytes=raw_bytes,
            text=text,
            fmt=fmt,
            filename=filename,
            input_kind=input_kind,
            decision=decision,
            match_decisions=match_decisions,
            project_id=project_id,
            record_events=record_events,
            request_id=request_id,
            producer=producer,
        )

    def restore_withheld_quotations(self, *, restore_map, text=None, proposals=None):
        from .outgoing_check import restore_withheld_quotations
        return restore_withheld_quotations(
            restore_map=restore_map,
            text=text,
            proposals=proposals,
        )

    def record_outgoing_check_event(
        self,
        project_id,
        *,
        event_type,
        check_id,
        input_kind='text',
        matches,
        total_match_count=None,
        handled_count=None,
        matches_truncated=False,
        draft_name='',
        receipt=None,
        require_receipt=False,
        request_id=None,
        producer='reading_room',
        require_enabled=False,
    ):
        from .outgoing_check import record_outgoing_check_event
        return record_outgoing_check_event(
            self,
            project_id,
            event_type=event_type,
            check_id=check_id,
            input_kind=input_kind,
            matches=matches,
            total_match_count=total_match_count,
            handled_count=handled_count,
            matches_truncated=matches_truncated,
            draft_name=draft_name,
            receipt=receipt,
            require_receipt=require_receipt,
            request_id=request_id,
            producer=producer,
            require_enabled=require_enabled,
        )
    def bibliography_record(self,target_id):
        works,edits=self._effective(self._catalog())
        is_passage=False;section_id=None
        if target_id in works:
            work=works[target_id];target=work;work_id=target_id
        else:
            with self._db() as db:
                row=db.execute('SELECT work_id,data FROM sections WHERE id=?',(target_id,)).fetchone()
                if row:
                    work_id=row['work_id'];target=json.loads(row['data']);section_id=target_id
                else:
                    passage=db.execute('SELECT work_id,section_id FROM passages WHERE id=?',(target_id,)).fetchone()
                    if not passage:raise ValueError('Unknown book, section, or passage.')
                    is_passage=True;work_id=passage['work_id'];section_id=passage['section_id']
                    target=json.loads(db.execute('SELECT data FROM sections WHERE id=?',(section_id,)).fetchone()[0])
                work=works[work_id]
        from .citations import _annotation
        base_id=section_id or target_id
        _,record=_annotation(edits,base_id,target.get('source_bibliography'))
        if is_passage:
            base_event,_=_annotation(edits,section_id,target.get('source_bibliography'))
            _,record=_annotation(edits,target_id,base_event)
        return {'id':target_id,'title':target['title'],'work_id':work_id,'work_title':work['title'],'is_section':target_id!=work_id,'is_passage':is_passage,'scope':'passage' if is_passage else 'section' if section_id else 'work','section_id':section_id,'record':record,'catalog_hints':{key:work.get('metadata',{}).get(key) for key in ('publisher','publication_year','edition','isbn','source_url')},'catalog_author':work.get('author','')}

    def list_courses(self, *, include_archived=False):
        from .projects import list_courses
        return list_courses(self, include_archived=include_archived)

    def course(self, course_id, *, with_holdings=False):
        from .projects import get_course
        return get_course(self, course_id, with_holdings=with_holdings)

    def course_holdings(self, course_id):
        from .projects import course_reading_holdings
        return course_reading_holdings(self, course_id)

    def create_course(
        self,
        *,
        term,
        title,
        ai_policy=_COURSE_UNSET,
        syllabus_ai_statement=_COURSE_UNSET,
        ai_policy_restrictions=None,
        ai_activity_rules=None,
        ai_activity_rule_updates=None,
        citation_style=None,
        reading_list=None,
        retain_until=None,
    ):
        from .projects import _UNSET, create_course
        return create_course(
            self,
            term=term,
            title=title,
            ai_policy=_UNSET if ai_policy is _COURSE_UNSET else ai_policy,
            syllabus_ai_statement=_UNSET if syllabus_ai_statement is _COURSE_UNSET else syllabus_ai_statement,
            ai_policy_restrictions=ai_policy_restrictions,
            ai_activity_rules=ai_activity_rules,
            ai_activity_rule_updates=ai_activity_rule_updates,
            citation_style=citation_style,
            reading_list=reading_list,
            retain_until=retain_until,
        )

    def update_course(self, course_id, **kwargs):
        from .projects import update_course
        return update_course(self, course_id, **kwargs)

    def rename_course(self, course_id, title):
        from .projects import rename_course
        return rename_course(self, course_id, title)

    def archive_course(self, course_id):
        from .projects import archive_course
        return archive_course(self, course_id)

    def unarchive_course(self, course_id):
        from .projects import unarchive_course
        return unarchive_course(self, course_id)

    def add_course_reading(self, course_id, *, title, author='', edition='', isbn='', requirement='required'):
        from .projects import add_course_reading
        return add_course_reading(self, course_id, title=title, author=author, edition=edition, isbn=isbn, requirement=requirement)

    def update_course_reading(self, course_id, reading_id, **kwargs):
        from .projects import update_course_reading
        return update_course_reading(self, course_id, reading_id, **kwargs)

    def remove_course_reading(self, course_id, reading_id):
        from .projects import remove_course_reading
        return remove_course_reading(self, course_id, reading_id)

    def migrate_series(self):
        from .projects import migrate_series_store
        return migrate_series_store(self)

    def list_projects(self, *, include_archived=False, course_id=None, standalone=False):
        from .projects import list_projects
        return list_projects(self, include_archived=include_archived, course_id=course_id, standalone=standalone)

    def project(self, project_id):
        from .projects import get_project
        return get_project(self, project_id)

    def create_project(
        self,
        *,
        title,
        course_id=None,
        description='',
        ai_policy='',
        ai_policy_restrictions=None,
        ai_activity_rules=None,
        ai_activity_rule_updates=None,
        citation_style=None,
        work_record_enabled=None,
        retain_until=None,
        link_chat_ids=(),
        request_id=None,
        producer='reading_room',
    ):
        if link_chat_ids:
            from .assistant.course_chat import create_project_with_linked_chats
            return create_project_with_linked_chats(
                self,
                title=title,
                course_id=course_id,
                description=description,
                ai_policy=ai_policy,
                ai_policy_restrictions=ai_policy_restrictions,
                ai_activity_rules=ai_activity_rules,
                ai_activity_rule_updates=ai_activity_rule_updates,
                citation_style=citation_style,
                work_record_enabled=work_record_enabled,
                retain_until=retain_until,
                link_chat_ids=link_chat_ids,
                request_id=request_id,
                producer=producer,
            )
        from .work_records import create_project_with_work_record
        return create_project_with_work_record(
            self,
            title=title,
            course_id=course_id,
            description=description,
            ai_policy=ai_policy,
            ai_policy_restrictions=ai_policy_restrictions,
            ai_activity_rules=ai_activity_rules,
            ai_activity_rule_updates=ai_activity_rule_updates,
            citation_style=citation_style,
            work_record_enabled=work_record_enabled,
            retain_until=retain_until,
            producer=producer,
        )

    def list_course_chats(self, course_id):
        from .assistant.course_chat import list_course_chats
        return list_course_chats(self, course_id)

    def create_course_chat(self, course_id, *, title=None, level=None):
        from .assistant.course_chat import create_course_chat
        return create_course_chat(self, course_id, title=title, level=level)

    def delete_course_chat(self, course_id, chat_id, *, confirmed=False, today=None):
        from .assistant.course_chat import delete_course_chat
        return delete_course_chat(self, course_id, chat_id, confirmed=confirmed, today=today)

    def link_chat_to_project(
        self,
        chat_id,
        project_id,
        *,
        expected_source_kind=None,
        expected_course_id=None,
        request_id=None,
    ):
        from .assistant.course_chat import link_chat_to_project
        return link_chat_to_project(
            self,
            chat_id,
            project_id,
            expected_source_kind=expected_source_kind,
            expected_course_id=expected_course_id,
            request_id=request_id,
        )

    def start_project_from_chat(
        self,
        chat_id,
        *,
        title,
        course_id=None,
        description='',
        ai_policy='',
        work_record_enabled=None,
        retain_until=None,
        expected_source_kind=None,
        expected_course_id=None,
        request_id=None,
        producer='reading_room',
    ):
        from .assistant.course_chat import start_project_from_chat
        return start_project_from_chat(
            self,
            chat_id,
            title=title,
            course_id=course_id,
            description=description,
            ai_policy=ai_policy,
            work_record_enabled=work_record_enabled,
            retain_until=retain_until,
            expected_source_kind=expected_source_kind,
            expected_course_id=expected_course_id,
            request_id=request_id,
            producer=producer,
        )

    def update_project(self, project_id, **kwargs):
        from .projects import update_project
        return update_project(self, project_id, **kwargs)

    def rename_project(self, project_id, title):
        from .projects import rename_project
        return rename_project(self, project_id, title)

    def archive_project(self, project_id):
        from .projects import archive_project
        return archive_project(self, project_id)

    def unarchive_project(self, project_id):
        from .projects import unarchive_project
        return unarchive_project(self, project_id)

    def record_project_ai_override(self, project_id, *, rule, reason, actor_name='Author', producer='reading_room'):
        from .projects import record_project_ai_override
        return record_project_ai_override(
            self,
            project_id,
            rule=rule,
            reason=reason,
            actor_name=actor_name,
            producer=producer,
        )

    def revoke_project_ai_override(self, project_id, override_id, *, reason='', actor_name='Author', producer='reading_room'):
        from .projects import revoke_project_ai_override
        return revoke_project_ai_override(
            self,
            project_id,
            override_id,
            reason=reason,
            actor_name=actor_name,
            producer=producer,
        )

    def agent_policy_settings(self):
        from .ai_policy import read_agent_policy_settings
        return read_agent_policy_settings(self.state)

    def configure_agent_policy(self, *, local_only_max_excerpt_chars=None, local_only_max_blocks=None):
        from .ai_policy import configure_agent_policy
        return configure_agent_policy(
            self,
            local_only_max_excerpt_chars=local_only_max_excerpt_chars,
            local_only_max_blocks=local_only_max_blocks,
        )

    def project_ai_policy(self, project_id):
        from .ai_policy import SOURCE_PERMISSION_PRECEDENCE_NOTE, read_agent_policy_settings
        from .work_records import _combined_ai_policy
        project = self.project(project_id)
        bounds = read_agent_policy_settings(self.state)
        return {
            'project_id': project['id'],
            'project_title': project['title'],
            'ai_policy_text': _combined_ai_policy(project),
            'course_ai_policy_text': project.get('course_ai_policy', ''),
            'syllabus_ai_statement': project.get('syllabus_ai_statement', ''),
            'project_ai_policy_text': project.get('ai_policy', ''),
            'course_restrictions': project['course_ai_policy_restrictions'],
            'project_restrictions': project['ai_policy_restrictions'],
            'inherited_restrictions': project['inherited_ai_policy_restrictions'],
            'effective_restrictions': project['effective_ai_policy_restrictions'],
            'restriction_sources': project['ai_policy_restriction_sources'],
            'course_activity_rules': project['course_ai_activity_rules'],
            'project_activity_rules': project['ai_activity_rules'],
            'inherited_activity_rules': project['inherited_ai_activity_rules'],
            'effective_activity_rules': project['effective_ai_activity_rules'],
            'activity_rule_sources': project['ai_activity_rule_sources'],
            'activity_rule_details': project['ai_activity_rule_details'],
            'activity_rules_blocked_by_forbid_all_ai': project['activity_rules_blocked_by_forbid_all_ai'],
            'activity_rule_enforcement_label': project['activity_rule_enforcement_label'],
            'activity_rule_enforcement_note': project['activity_rule_enforcement_note'],
            'citation_style': project['citation_style'],
            'course_citation_style': project['course_citation_style'],
            'effective_citation_style': project['effective_citation_style'],
            'effective_citation_style_label': project['effective_citation_style_label'],
            'citation_style_source': project['citation_style_source'],
            'citation_style_note': project['citation_style_note'],
            'active_overrides': project['active_ai_policy_overrides'],
            'all_overrides': project['ai_policy_overrides'],
            'local_only_excerpt_bounds': {
                'max_excerpt_chars': bounds['local_only_max_excerpt_chars'],
                'max_blocks': bounds['local_only_max_blocks'],
            },
            'source_permission_precedence': SOURCE_PERMISSION_PRECEDENCE_NOTE,
        }

    def agent_context(self, project_id, *, agent_name=None):
        from .agent_checkpoint import build_agent_context
        return build_agent_context(self, project_id=project_id, agent_name=agent_name)

    def work_record_store(self):
        from .work_records import work_record_store
        return work_record_store(self)

    def project_work_record(self, project_id, *, today=None):
        from .work_records import get_project_work_record
        return get_project_work_record(self, project_id, today=today)

    def set_project_work_record(self, project_id, *, enabled, producer='reading_room'):
        from .work_records import set_project_work_record
        return set_project_work_record(self, project_id, enabled=enabled, producer=producer)

    def record_project_activity(self, project_id, *, actor, entry_type, summary, details=None, producer='reading_room', category=None, attestation='system_recorded', timestamp=None, require_enabled=False):
        from .work_records import record_project_activity
        return record_project_activity(
            self,
            project_id,
            actor=actor,
            entry_type=entry_type,
            summary=summary,
            details=details,
            producer=producer,
            category=category,
            attestation=attestation,
            timestamp=timestamp,
            require_enabled=require_enabled,
        )

    def mark_read(self, project_id, *, unit_id=None, passage_id=None, note='', actor=None, producer='reading_room', timestamp=None):
        from .work_records import mark_source_read
        return mark_source_read(
            self,
            project_id,
            unit_id=unit_id,
            passage_id=passage_id,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def record_quotation_verification(self, project_id, *, selection_id=None, passage_id=None, unit_id=None, segment_id=None, locator=None, evidence='', note='', actor=None, producer='reading_room', timestamp=None, request_id=None):
        from .work_records import record_quotation_verification
        return record_quotation_verification(
            self,
            project_id,
            selection_id=selection_id,
            passage_id=passage_id,
            unit_id=unit_id,
            segment_id=segment_id,
            locator=locator,
            evidence=evidence,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
            request_id=request_id,
        )

    def record_work_entry(self, project_id, *, actor, entry_type, summary, category=None, details=None, producer='reading_room', attestation='system_recorded', timestamp=None):
        from .work_records import record_project_entry
        return record_project_entry(
            self,
            project_id,
            actor=actor,
            entry_type=entry_type,
            summary=summary,
            category=category,
            details=details,
            producer=producer,
            attestation=attestation,
            timestamp=timestamp,
        )

    def add_manual_ai_entry(self, project_id, *, event_date, tool, description, actor=None, producer='reading_room', timestamp=None):
        from .work_records import add_manual_ai_entry
        return add_manual_ai_entry(
            self,
            project_id,
            event_date=event_date,
            tool=tool,
            description=description,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def produce_work_record_fingerprint(
        self,
        project_id,
        *,
        note='',
        actor=None,
        producer='reading_room',
        timestamp=None,
    ):
        from .work_records import produce_work_record_fingerprint
        return produce_work_record_fingerprint(
            self,
            project_id,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def add_work_note(self, project_id, *, note_category, text, note_date=None, source='', actor=None, producer='reading_room', timestamp=None, note_id=None):
        from .work_records import add_work_note
        return add_work_note(
            self,
            project_id,
            note_category=note_category,
            text=text,
            note_date=note_date,
            source=source,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
            note_id=note_id,
        )

    def confirm_work_note(self, project_id, note_id, *, note='', actor=None, producer='reading_room', timestamp=None):
        from .work_records import confirm_work_note
        return confirm_work_note(
            self,
            project_id,
            note_id,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def edit_work_note(self, project_id, note_id, *, note_date=None, note_category=None, text=None, source=None, clear_source=False, revision_note='', actor=None, producer='reading_room', timestamp=None):
        from .work_records import edit_work_note
        return edit_work_note(
            self,
            project_id,
            note_id,
            note_date=note_date,
            note_category=note_category,
            text=text,
            source=source,
            clear_source=clear_source,
            revision_note=revision_note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def dismiss_work_note(self, project_id, note_id, *, reason='', actor=None, producer='reading_room', timestamp=None):
        from .work_records import dismiss_work_note
        return dismiss_work_note(
            self,
            project_id,
            note_id,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def attach_work_record_evidence(self, project_id, source_path, *, kind, source_label, event_date=None, note='', actor=None, producer='reading_room', archived_at=None, timestamp=None, max_bytes=None, display_source_path=None):
        from .work_records import attach_work_record_evidence
        return attach_work_record_evidence(
            self,
            project_id,
            source_path,
            kind=kind,
            source_label=source_label,
            event_date=event_date,
            note=note,
            actor=actor,
            producer=producer,
            archived_at=archived_at,
            timestamp=timestamp,
            max_bytes=max_bytes,
            display_source_path=display_source_path,
        )

    def unlink_work_record_evidence(self, project_id, attachment_id, *, reason='', actor=None, producer='reading_room', timestamp=None):
        from .work_records import unlink_work_record_evidence
        return unlink_work_record_evidence(
            self,
            project_id,
            attachment_id,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def list_work_record_attachments(self, project_id):
        from .work_records import list_work_record_attachments
        return list_work_record_attachments(self, project_id)

    def work_record_attachment_text(self, project_id, attachment_id):
        from .work_records import get_project_attachment_text
        return get_project_attachment_text(self, project_id, attachment_id)

    def verify_work_record(self, project_id, *, against=None):
        from .work_records import verify_project_work_record
        return verify_project_work_record(self, project_id, against=against)

    def recover_work_record(self, project_id):
        from .work_records import recover_project_work_record
        return recover_project_work_record(self, project_id)

    def export_work_record(self, project_id, *, fmt='html', export_scope=None):
        from .work_records import export_project_work_record
        return export_project_work_record(self, project_id, fmt=fmt, export_scope=export_scope)

    def seal_work_record_submission(
        self,
        project_id,
        *,
        disclosure_text,
        source_path=None,
        file_bytes=None,
        filename=None,
        note='',
        actor=None,
        producer='reading_room',
        timestamp=None,
        max_bytes=None,
    ):
        from .work_records import seal_project_submission
        return seal_project_submission(
            self,
            project_id,
            disclosure_text=disclosure_text,
            source_path=source_path,
            file_bytes=file_bytes,
            filename=filename,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
            max_bytes=max_bytes,
        )

    def export_submission_bundle(self, project_id, *, fmt='zip', export_scope=None):
        from .work_records import export_project_submission_bundle
        return export_project_submission_bundle(self, project_id, fmt=fmt, export_scope=export_scope)

    def redact_work_record_entry(
        self,
        project_id,
        *,
        entry_id,
        field,
        start,
        end,
        reason='',
        export_scope='all',
        actor=None,
        producer='reading_room',
        timestamp=None,
    ):
        from .work_records import redact_project_entry
        return redact_project_entry(
            self,
            project_id,
            entry_id=entry_id,
            field=field,
            start=start,
            end=end,
            reason=reason,
            export_scope=export_scope,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def redact_work_record_conversation_turn(
        self,
        project_id,
        *,
        conversation_id,
        turn_index,
        start,
        end,
        field='text',
        reason='',
        export_scope='all',
        actor=None,
        producer='reading_room',
        timestamp=None,
    ):
        from .work_records import redact_project_conversation_turn
        return redact_project_conversation_turn(
            self,
            project_id,
            conversation_id=conversation_id,
            turn_index=turn_index,
            start=start,
            end=end,
            field=field,
            reason=reason,
            export_scope=export_scope,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def redact_work_record_attachment(
        self,
        project_id,
        *,
        attachment_id,
        start,
        end,
        field='content',
        reason='',
        export_scope='all',
        actor=None,
        producer='reading_room',
        timestamp=None,
    ):
        from .work_records import redact_project_attachment
        return redact_project_attachment(
            self,
            project_id,
            attachment_id=attachment_id,
            start=start,
            end=end,
            field=field,
            reason=reason,
            export_scope=export_scope,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def remove_work_record_redaction(
        self,
        project_id,
        redaction_id,
        *,
        reason='',
        actor=None,
        producer='reading_room',
        timestamp=None,
    ):
        from .work_records import remove_project_redaction
        return remove_project_redaction(
            self,
            project_id,
            redaction_id,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )

    def work_record_conversation_turns(self, project_id, conversation_id):
        from .work_records import get_project_conversation_turns
        return get_project_conversation_turns(self, project_id, conversation_id)

    def delete_work_record(
        self,
        project_id,
        *,
        confirm=False,
        confirm_project_id=None,
        acknowledge_retention_risk=False,
        today=None,
    ):
        from .work_records import delete_project_work_record
        return delete_project_work_record(
            self,
            project_id,
            confirm=confirm,
            confirm_project_id=confirm_project_id,
            acknowledge_retention_risk=acknowledge_retention_risk,
            today=today,
        )

    def import_work_record_conversation(
        self,
        source_path,
        *,
        fmt='auto',
        title='',
        project_ids=None,
        note='',
        actor=None,
        producer='reading_room',
        imported_at=None,
        timestamp=None,
        display_source_path=None,
    ):
        from .work_records import import_work_record_conversation
        return import_work_record_conversation(
            self,
            source_path,
            fmt=fmt,
            title=title,
            project_ids=project_ids,
            note=note,
            actor=actor,
            producer=producer,
            imported_at=imported_at,
            timestamp=timestamp,
            display_source_path=display_source_path,
        )

    def link_work_record_conversation(
        self,
        conversation_id,
        project_ids,
        *,
        note='',
        actor=None,
        producer='reading_room',
        timestamp=None,
        resume=False,
    ):
        from .work_records import link_work_record_conversation
        return link_work_record_conversation(
            self,
            conversation_id,
            project_ids,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
            resume=resume,
        )

    def unlink_work_record_conversation(
        self,
        conversation_id,
        project_ids,
        *,
        reason='',
        actor=None,
        producer='reading_room',
        timestamp=None,
        resume=False,
    ):
        from .work_records import unlink_work_record_conversation
        return unlink_work_record_conversation(
            self,
            conversation_id,
            project_ids,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
            resume=resume,
        )

    def list_work_record_conversations(self, *, project_id=None):
        from .work_records import list_work_record_conversations
        return list_work_record_conversations(self, project_id=project_id)

    def snapshot_proofread_draft(
        self,
        project_id,
        *,
        draft_path,
        agent_name=None,
        producer='reading_room',
        display_source_path=None,
    ):
        from .work_records import capture_proofread_draft_snapshot
        return capture_proofread_draft_snapshot(
            self,
            project_id,
            draft_path=draft_path,
            agent_name=agent_name,
            producer=producer,
            display_source_path=display_source_path,
        )

    def record_proofread_pass(
        self,
        project_id,
        *,
        agent_name,
        draft_path=None,
        snapshot_id=None,
        edits_payload=None,
        edits_json=None,
        conversation_id=None,
        attachment_id=None,
        producer='reading_room',
    ):
        from .work_records import record_proofread_pass
        return record_proofread_pass(
            self,
            project_id,
            agent_name=agent_name,
            draft_path=draft_path,
            snapshot_id=snapshot_id,
            edits_payload=edits_payload,
            edits_json=edits_json,
            conversation_id=conversation_id,
            attachment_id=attachment_id,
            producer=producer,
        )

    def reconcile_proofread_pass(
        self,
        project_id,
        *,
        draft_path,
        pass_id=None,
        agent_name=None,
        producer='reading_room',
    ):
        from .work_records import reconcile_proofread_pass
        return reconcile_proofread_pass(
            self,
            project_id,
            draft_path=draft_path,
            pass_id=pass_id,
            agent_name=agent_name,
            producer=producer,
        )

    def confirm_proofread_decisions(
        self,
        project_id,
        *,
        pass_id,
        decisions,
        note='',
        producer='reading_room',
        checked_draft_sha256=None,
    ):
        from .work_records import confirm_proofread_decisions
        return confirm_proofread_decisions(
            self,
            project_id,
            pass_id=pass_id,
            decisions=decisions,
            note=note,
            producer=producer,
            checked_draft_sha256=checked_draft_sha256,
        )

    def pre_submission_check(
        self,
        project_id,
        *,
        file_path=None,
        raw_bytes=None,
        text=None,
        fmt=None,
        filename='',
        agent_name=None,
        include_assistive_tech=None,
        producer='reading_room',
    ):
        from .pre_submission_check import run_pre_submission_check
        return run_pre_submission_check(
            self,
            project_id,
            file_path=file_path,
            raw_bytes=raw_bytes,
            text=text,
            fmt=fmt,
            filename=filename,
            agent_name=agent_name,
            include_assistive_tech=include_assistive_tech,
            producer=producer,
        )

    def pre_submission_acknowledgments(self, project_id, *, include_revoked=False):
        from .pre_submission_check import list_pre_submission_acknowledgments
        return list_pre_submission_acknowledgments(
            self,
            project_id,
            include_revoked=include_revoked,
        )

    def acknowledge_pre_submission_finding(
        self,
        project_id,
        *,
        finding_kind,
        target_key,
        target_sha256,
        reason,
        finding_label='',
        actor=None,
        producer='reading_room',
        request_id=None,
    ):
        from .pre_submission_check import acknowledge_pre_submission_finding
        return acknowledge_pre_submission_finding(
            self,
            project_id,
            finding_kind=finding_kind,
            target_key=target_key,
            target_sha256=target_sha256,
            reason=reason,
            finding_label=finding_label,
            actor=actor,
            producer=producer,
            request_id=request_id,
        )

    def revoke_pre_submission_acknowledgment(
        self,
        project_id,
        acknowledgment_id,
        *,
        reason='',
        actor=None,
        producer='reading_room',
        request_id=None,
    ):
        from .pre_submission_check import revoke_pre_submission_acknowledgment
        return revoke_pre_submission_acknowledgment(
            self,
            project_id,
            acknowledgment_id,
            reason=reason,
            actor=actor,
            producer=producer,
            request_id=request_id,
        )

    def set_project_assistive_technology_disclosure(self, project_id, *, enabled):
        from .projects import set_project_assistive_technology_disclosure
        return set_project_assistive_technology_disclosure(
            self,
            project_id,
            enabled=enabled,
        )

    def finish_submit_page_data(self, project_id):
        from .finish_submit import finish_submit_page_data
        return finish_submit_page_data(self, project_id)

    def finish_submit_run_check(
        self,
        project_id,
        *,
        draft_source='upload',
        raw_bytes=None,
        text=None,
        file_path=None,
        fmt=None,
        filename='',
        download_filename=None,
        expected_mtime_ns=None,
        expected_size=None,
        include_assistive_tech=None,
        producer='reading_room_ui',
    ):
        from .finish_submit import finish_submit_run_check
        return finish_submit_run_check(
            self,
            project_id,
            draft_source=draft_source,
            raw_bytes=raw_bytes,
            text=text,
            file_path=file_path,
            fmt=fmt,
            filename=filename,
            download_filename=download_filename,
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
            include_assistive_tech=include_assistive_tech,
            producer=producer,
        )

    def finish_submit_save_disclosure(
        self,
        project_id,
        *,
        disclosure_text,
        include_assistive_tech=None,
        request_id=None,
        producer='reading_room_ui',
    ):
        from .finish_submit import finish_submit_save_disclosure
        return finish_submit_save_disclosure(
            self,
            project_id,
            disclosure_text=disclosure_text,
            include_assistive_tech=include_assistive_tech,
            request_id=request_id,
            producer=producer,
        )

    def finish_submit_create_stamp(self, project_id, *, note='', producer='reading_room_ui'):
        from .finish_submit import finish_submit_create_stamp
        return finish_submit_create_stamp(
            self,
            project_id,
            note=note,
            producer=producer,
        )

    def finish_submit_seal_submission(
        self,
        project_id,
        *,
        disclosure_text=None,
        source_path=None,
        file_bytes=None,
        filename=None,
        no_file=False,
        note='',
        producer='reading_room_ui',
    ):
        from .finish_submit import finish_submit_seal_submission
        return finish_submit_seal_submission(
            self,
            project_id,
            disclosure_text=disclosure_text,
            source_path=source_path,
            file_bytes=file_bytes,
            filename=filename,
            no_file=no_file,
            note=note,
            producer=producer,
        )

    def finish_submit_update_step(
        self,
        project_id,
        *,
        step_id,
        action,
        export_scope='all',
        exported_head_seq=None,
        exported_submission_id=None,
        stamp_entry_id=None,
    ):
        from .finish_submit import finish_submit_update_step
        return finish_submit_update_step(
            self,
            project_id,
            step_id=step_id,
            action=action,
            export_scope=export_scope,
            exported_head_seq=exported_head_seq,
            exported_submission_id=exported_submission_id,
            stamp_entry_id=stamp_entry_id,
        )

    def usage(self, limit=50, *, project_id=None):
        from .projects import enrich_usage_event, load_store
        events = list(reversed(jsonl(self.state / 'usage.jsonl')))
        if project_id is not None:
            events = [e for e in events if e.get('project_id') == project_id]
        bounded = events[:max(1, min(int(limit), 1000))]
        store = None
        if any(isinstance(event.get('project_id'), str) and event.get('project_id') for event in bounded):
            try:
                store = load_store(self)
            except (ValueError, OSError):
                store = None
        return [enrich_usage_event(store, event) for event in bounded]

    def record_usage(self, data, *, actor=None, producer='reading_room', _citation=None):
        from . import work_records
        from .projects import enrich_usage_event, load_store, validate_usage_project
        from .work_record import Actor, validate_producer
        if not isinstance(data, dict):
            raise ValueError('Usage event must be a JSON object.')
        if data.get('kind') not in ('inspected', 'offered', 'recommended', 'selected', 'used'):
            raise ValueError('Unknown usage event kind.')
        if not data.get('evidence'):
            raise ValueError('Usage events need an evidence link or explicit action.')
        if actor is not None:
            Actor.from_dict(actor)
        validate_producer(producer)
        payload = {
            k: v
            for k, v in data.items()
            if k not in ('project_summary', 'legacy_project_label', 'work_record_decision', 'project_migration')
        }
        raw_request_id = payload.get('request_id')
        cleaned_request_id = None
        if raw_request_id is not None and raw_request_id != '':
            if not isinstance(raw_request_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', raw_request_id):
                raise ValueError('Usage event request_id must be a valid identifier.')
            cleaned_request_id = raw_request_id
            payload['request_id'] = cleaned_request_id
        else:
            payload.pop('request_id', None)
        if 'project_id' in payload and payload['project_id'] is None:
            del payload['project_id']
        if payload.get('passage_id') and not payload.get('target_scope') and payload.get('target_id') in (None, ''):
            payload = {**payload, 'target_scope': 'passage', 'target_id': payload['passage_id']}
        rec_id = payload.get('id') or (stable('use', cleaned_request_id) if cleaned_request_id else uid('use'))
        rec = {**payload, 'id': rec_id, 'created_at': payload.get('created_at') or now()}
        with writer(self.state):
            from .usage_migration import recover_pending_migrations_if_needed_locked
            recover_pending_migrations_if_needed_locked(self)
            existing = next(
                (
                    e
                    for e in jsonl(self.state / 'usage.jsonl')
                    if e.get('id') == rec['id'] or (cleaned_request_id and e.get('request_id') == cleaned_request_id)
                ),
                None,
            )
            if existing is not None:
                if payload.get('id') and existing.get('id') != payload.get('id'):
                    raise ValueError('That request_id was already used for a different usage event.')
                if cleaned_request_id:
                    semantic_usage_keys = (
                        'work_id',
                        'unit_id',
                        'passage_id',
                        'selection_id',
                        'target_scope',
                        'target_id',
                        'kind',
                        'purpose',
                        'project',
                        'notes',
                        'evidence',
                        'destination',
                    )
                    if any(
                        ('' if existing.get(k) is None else existing.get(k))
                        != ('' if rec.get(k) is None else rec.get(k))
                        for k in semantic_usage_keys
                    ) or existing.get('locator') != rec.get('locator'):
                        raise ValueError('That request_id was already used for a different usage event.')
                recovered_entry = work_records.recover_usage_retry_activity_locked(
                    self, existing, citation=_citation
                )
                store = None
                if isinstance(existing.get('project_id'), str) and existing.get('project_id'):
                    try:
                        store = load_store(self)
                    except (ValueError, OSError):
                        store = None
                result = {'duplicate': True, **enrich_usage_event(store, existing)}
                if recovered_entry is not None:
                    result['work_record_entry'] = recovered_entry
                return result
            store = None
            prepared = None
            project = None
            entry_id = None
            pending_id = None
            if 'project_id' in rec:
                store = load_store(self)
                validate_usage_project(store, rec['project_id'])
                project = work_records.preflight_project_activity(
                    self, rec['project_id'], actor=actor, producer=producer, _writer_held=True
                )
                store = load_store(self)
                if project is not None:
                    prepared = work_records.prepare_usage_activity(
                        self,
                        project['id'],
                        rec,
                        citation=_citation,
                        actor=actor,
                        producer=producer,
                    )
                    if prepared is not None:
                        entry_id = stable('wre_use', project['id'], rec['id'])
                        pending_id = work_records.stage_pending_activity_locked(
                            self,
                            kind='usage',
                            project_id=project['id'],
                            entry_id=entry_id,
                            primary_key={'usage_id': rec['id']},
                            prepared=prepared,
                        )
            decision_project_id = (
                project['id']
                if project is not None
                else (rec.get('project_id') if isinstance(rec.get('project_id'), str) and rec.get('project_id').strip() else None)
            )
            rec['work_record_decision'] = work_records.build_work_record_decision(
                project_id=decision_project_id,
                authorized=bool(prepared is not None and project is not None and entry_id is not None),
                entry_id=entry_id,
                actor=actor,
                producer=producer,
                work_record_generation=(
                    work_records.project_work_record_generation_locked(self, project['id'])
                    if project is not None
                    else 0
                ),
            )
            append_jsonl(self.state / 'usage.jsonl', rec)
            enriched = enrich_usage_event(store, rec)
            if prepared is not None and project is not None and entry_id is not None and pending_id is not None:
                work_entry = work_records.record_project_activity(
                    self,
                    project['id'],
                    **prepared,
                    entry_id=entry_id,
                    _writer_held=True,
                    _idempotent=True,
                    _flush_pending=False,
                )
                work_records.clear_pending_activity_locked(self, project['id'], pending_id)
                if work_entry is not None:
                    enriched['work_record_entry'] = work_entry
        return enriched

    def recover_target_usage_request(self, scope, target_id, allowed):
        """Return or recover an already-committed target usage event by request_id without rereading the source."""
        from . import work_records
        from .projects import enrich_usage_event, load_store

        raw_request_id = allowed.get('request_id')
        if raw_request_id is None or raw_request_id == '':
            return None
        if not isinstance(raw_request_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', raw_request_id):
            raise ValueError('Usage event request_id must be a valid identifier.')
        rec_id = stable('use', raw_request_id)
        with writer(self.state):
            from .usage_migration import recover_pending_migrations_if_needed_locked
            recover_pending_migrations_if_needed_locked(self)
            existing = next(
                (
                    e
                    for e in jsonl(self.state / 'usage.jsonl')
                    if e.get('id') == rec_id or e.get('request_id') == raw_request_id
                ),
                None,
            )
            if existing is None:
                return None
            scope_id_key = 'selection_id' if scope == 'selection' else 'unit_id'
            if (
                existing.get('target_scope') != scope
                or existing.get('target_id') != target_id
                or existing.get(scope_id_key) != target_id
                or any(
                    ('' if existing.get(k) is None else existing.get(k))
                    != ('' if allowed.get(k) is None else allowed.get(k))
                    for k in ('kind', 'purpose', 'project', 'notes', 'evidence', 'destination')
                )
                or existing.get('locator') != allowed.get('locator')
            ):
                raise ValueError('That request_id was already used for a different usage event.')
            recovered_entry = work_records.recover_usage_retry_activity_locked(self, existing)
            store = None
            if isinstance(existing.get('project_id'), str) and existing.get('project_id'):
                try:
                    store = load_store(self)
                except (ValueError, OSError):
                    store = None
            result = {'duplicate': True, **enrich_usage_event(store, existing)}
            if recovered_entry is not None:
                result['work_record_entry'] = recovered_entry
            return result

    def usage_migration_status(self):
        from .usage_migration import usage_migration_status
        return usage_migration_status(self)

    def propose_usage_migration(self, *, rules=None, rules_path=None, out=None, include_unassigned=False):
        from .usage_migration import propose_usage_migration
        return propose_usage_migration(
            self,
            rules=rules,
            rules_path=rules_path,
            out=out,
            include_unassigned=include_unassigned,
        )

    def validate_usage_migration(self, plan):
        from .usage_migration import validate_usage_migration
        return validate_usage_migration(self, plan)

    def apply_usage_migration(self, plan, *, confirm=False, confirmed_by='', confirmation_note=''):
        from .usage_migration import apply_usage_migration
        return apply_usage_migration(
            self,
            plan,
            confirm=confirm,
            confirmed_by=confirmed_by,
            confirmation_note=confirmation_note,
        )

    def rollback_usage_migration(self, backup_id=None, *, force=False):
        from .usage_migration import rollback_usage_migration
        return rollback_usage_migration(self, backup_id, force=force)
