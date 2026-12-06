"""Accessible citation views; the renderer and durable metadata live in shared services."""
from __future__ import annotations
import json
from urllib.parse import quote
from fastapi import HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from .citations import _display as contributor_name
from .project_web import optional_project_choices
from .projects import ProjectNotFoundError
from .storage import stable
from .work_record import WorkRecordIntegrityError

TEXT_FIELDS={'title':'Title','short_title':'Short title (optional)','publisher':'Publisher','year':'Publication year of this edition','edition':'Edition statement (optional)','volume':'Volume number (optional)','volume_title':'Volume title (optional)','url':'Stable source URL (optional)','doi':'DOI (optional)','format':'Format (for example, EPUB)'}
SCRIPTURE_FIELDS={'bible_translation':'Bible translation — full name (Scripture only)', 'bible_translation_short':'Bible translation — abbreviation (optional)'}
TEXT_FIELDS.update(SCRIPTURE_FIELDS)
CONTRIBUTION_FIELDS=('title','short_title',*SCRIPTURE_FIELDS)


def register_citation_routes(app, library, page, form, call, identifier):
    def supplied_locator(data):
        value=data.get('locator_value','').strip()
        if not value:return None
        return {'type':data.get('locator_type','section'),'value':value,
                'verified':data.get('locator_verified')=='yes','evidence':data.get('locator_evidence','').strip()}

    async def render_citation(request,passage_id,locator=None,saved=False,segment=None,message=''):
        result=await call('cite',identifier(passage_id),locator=locator,segment_id=identifier(segment) if segment else None)
        reading=await call('read',passage_id,context=0)
        projects,projects_error=await optional_project_choices(library,call)
        return page(request,'citation.html',title='Cite this passage',nav='books',citation=result,passage=reading['passage'],section=reading['section'],locator=locator or {},locator_type=(locator or {}).get('type',''),locator_value=(locator or {}).get('value',''),saved=saved,segment_id=segment or result.get('segment_id',''),projects=projects,projects_error=projects_error,message=message)

    @app.get('/cite/{passage_id}')
    async def citation_page(request:Request,passage_id:str,locator_type:str=Query('',max_length=20),locator_value:str=Query('',max_length=300),saved:bool=False,segment:str=Query('',max_length=160)):
        locator={'type':locator_type,'value':locator_value,'verified':False} if locator_value else None
        return await render_citation(request,passage_id,locator,saved,segment)

    @app.post('/cite/{passage_id}/preview')
    async def preview_citation(request:Request,passage_id:str):
        data=await form(request)
        locator=supplied_locator(data)
        segment=data.get('segment')
        project_id=data.get('project_id','').strip()
        if project_id:
            if len(project_id)>160:raise HTTPException(400,'That item identifier is not valid.')
            identifier(project_id)
        request_id = data.get('request_id', '').strip()
        if request_id:
            if len(request_id) > 160:
                raise HTTPException(400, 'That item identifier is not valid.')
            identifier(request_id)
        message=''
        recorded=None
        if project_id and locator and locator.get('verified') is True and hasattr(library,'record_quotation_verification'):
            try:
                verify_kwargs={'passage_id':identifier(passage_id),'segment_id':identifier(segment) if segment else None,'locator':locator,'evidence':locator.get('evidence',''),'producer':'reading_room_ui'}
                if request_id:
                    verify_kwargs['request_id']=request_id
                recorded=await call('record_quotation_verification',project_id,**verify_kwargs)
            except ProjectNotFoundError as exc:
                raise HTTPException(404,str(exc)) from None
            except WorkRecordIntegrityError as exc:
                raise HTTPException(409,str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400,str(exc)) from None
            message=recorded.get('message') or ''
        try:
            return await render_citation(request,passage_id,locator,segment=segment,message=message)
        except (ValueError,LookupError,OSError) as exc:
            if isinstance(recorded,dict) and recorded.get('recorded'):
                projects,projects_error=await optional_project_choices(library,call)
                entry=recorded.get('entry')
                details=entry.get('details') if isinstance(entry,dict) and isinstance(entry.get('details'),dict) else {}
                warning_text=(
                    'The source file is currently unavailable; your earlier verification remains saved.'
                    if isinstance(exc,OSError)
                    else str(exc)
                )
                fallback_citation={
                    'full_note':details.get('full_note',''),
                    'short_note':'',
                    'bibliography':'',
                    'needs_review':True,
                    'missing_fields':[],
                    'review_fields':[],
                    'warnings':[warning_text],
                    'locator':locator or {},
                }
                clean_passage_id=identifier(passage_id)
                fallback_passage={
                    'id':clean_passage_id,
                    'work_id':details.get('work_id',''),
                    'title':details.get('work_title') or details.get('section_title') or clean_passage_id,
                    'location':details.get('locator',''),
                }
                fallback_section={'id':'','title':details.get('section_title','')}
                return page(
                    request,
                    'citation.html',
                    title='Cite this passage',
                    nav='books',
                    citation=fallback_citation,
                    passage=fallback_passage,
                    section=fallback_section,
                    locator=locator or {},
                    locator_type=(locator or {}).get('type',''),
                    locator_value=(locator or {}).get('value',''),
                    saved=False,
                    segment_id=segment or '',
                    projects=projects,
                    projects_error=projects_error,
                    message=message,
                )
            raise

    @app.get('/api/cite/{passage_id}')
    async def api_citation(passage_id:str,segment:str=Query('',max_length=160)):
        return await call('cite',identifier(passage_id),segment_id=identifier(segment) if segment else None)

    async def citation_download(passage_id,format,locator=None,segment=None):
        if format=='csl':
            exported=await call('export_csl_json',identifier(passage_id),scope='passage',locator=locator,segment_id=identifier(segment) if segment else None)
            return JSONResponse(exported['items'],media_type='application/vnd.citationstyles.csl+json',headers={'Content-Disposition':f'attachment; filename="{exported["filename"]}"'})
        result=await call('cite',identifier(passage_id),locator=locator,segment_id=identifier(segment) if segment else None)
        if format=='json':return JSONResponse(result,headers={'Content-Disposition':'attachment; filename="citation.json"'})
        if format not in ('txt','md'):raise HTTPException(400,'Choose a text, Markdown, JSON, or CSL-JSON export.')
        values=result.get('markdown',result) if format=='md' else result
        content='\n\n'.join(label+'\n'+values.get(key,result[key]) for label,key in [('Full note','full_note'),('Shortened note','short_note'),('Bibliography','bibliography')])
        if result.get('component_citations'):
            content='Choose the source component you used.\n\n'+'\n\n'.join(item['text_type'].replace('_',' ').capitalize()+': '+item['attribution']+'\n'+(item.get('markdown',item) if format=='md' else item)['full_note']+'\n'+item['links']['local_citation'] for item in result['component_citations'])
        if result.get('warnings'):content+='\n\nReview before citing:\n'+'\n'.join('- '+str(w) for w in result['warnings'])
        return Response(content+'\n',media_type='text/plain; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="citation.{format}"'})

    @app.get('/cite/{passage_id}/export')
    async def export_citation(passage_id:str,format:str='txt',locator_type:str=Query('',max_length=20),locator_value:str=Query('',max_length=300),segment:str=Query('',max_length=160)):
        locator={'type':locator_type,'value':locator_value,'verified':False} if locator_value else None
        return await citation_download(passage_id,format,locator,segment)

    @app.post('/cite/{passage_id}/export')
    async def export_verified_citation(request:Request,passage_id:str):
        data=await form(request)
        return await citation_download(passage_id,data.get('format','txt'),supplied_locator(data),data.get('segment'))

    @app.get('/bibliography/{target_id}')
    async def bibliography_page(request:Request,target_id:str,passage:str=Query('',max_length=160),saved:bool=False,unchanged:bool=False):
        target=await call('bibliography_record',identifier(target_id))
        container=await call('bibliography_record',target['work_id']) if target['is_section'] else target
        projects,projects_error=await optional_project_choices(library,call)
        return page(request,'bibliography.html',title='Citation details',nav='books',target=target,fields={k:v for k,v in TEXT_FIELDS.items() if (target['is_section'] and k in CONTRIBUTION_FIELDS) or (not target['is_section'] and k not in SCRIPTURE_FIELDS)},roles=('authors','translators') if target['is_section'] else ('authors','editors','translators'),contributor_name=contributor_name,inherited_translators=container['record'].get('translators') or [],passage_id=identifier(passage) if passage else '',saved=saved,unchanged=unchanged,projects=projects,projects_error=projects_error)

    @app.post('/bibliography/{target_id}')
    async def save_bibliography(request:Request,target_id:str):
        data=await form(request); target=await call('bibliography_record',identifier(target_id))
        passage=identifier(data['passage_id']) if data.get('passage_id') else ''
        evidence=data.get('evidence','').strip()
        if not evidence or len(evidence)>4000:raise HTTPException(400,'Give the title-page or publication details you checked, with a source location.')
        text_fields={key:data.get(key,'').strip() for key in TEXT_FIELDS if (target['is_section'] and key in CONTRIBUTION_FIELDS) or (not target['is_section'] and key not in SCRIPTURE_FIELDS)}
        if any(len(value)>2000 for value in text_fields.values()):raise HTTPException(400,'Please shorten the citation field to 2,000 characters or fewer.')
        patch=dict(text_fields)
        roles=('authors','translators') if target['is_section'] else ('authors','editors','translators')
        form_roles={}
        for role in roles:
            if role=='translators' and target['is_section'] and data.get('translators_override')!='yes':
                # Null clears an old section override and restores the container.
                patch[role]=None
                form_roles[role]=None
                continue
            names=data.get(role,'').splitlines(); shorts=data.get(role+'_short','').splitlines(); people=[]; submitted_people=[]
            if len(names)>50:raise HTTPException(400,'Use 50 or fewer names for each role.')
            existing=target['record'].get(role) or []; used=set()
            for i,name in enumerate(names):
                name=name.strip()
                if not name:continue
                short=shorts[i].strip() if i<len(shorts) else ''
                submitted_people.append([name,short])
                # Preserve structure, suffixes and name order when only a short
                # name changes or an existing contributor is moved in the list.
                matches=[j for j,old in enumerate(existing) if j not in used and contributor_name(old)==name]
                match=i if i in matches else matches[0] if len(matches)==1 else None
                if match is not None:
                    used.add(match); person=dict(existing[match])
                    if short!=person.get('short',''):
                        if short:person['short']=short
                        else:person.pop('short',None)
                else:
                    if len(name)>500:raise HTTPException(400,'Please shorten each new contributor name to 500 characters or fewer.')
                    person={'literal':name,**({'short':short} if short else {})}
                people.append(person)
            form_roles[role]=submitted_people
            if role=='authors' and data.get('authors_absent')=='yes':
                if people:raise HTTPException(400,'Clear the author names or uncheck the verified absence of a named author.')
                patch[role]=[]
            else:
                # A blank author field is unknown, not proof of anonymity.
                explicit_empty=(role=='translators' and target['is_section']) or (role!='authors' and target['record'].get(role)==[])
                patch[role]=people if people or explicit_empty else None
        kind=None; scope=None
        if target['is_section']:
            kind=data.get('type','chapter')
            if kind not in ('chapter','poem','entry','scripture'):raise HTTPException(400,'Choose the contribution type.')
            patch['type']=kind
            scope=data.get('scripture_scope','') or None
            if scope not in (None,'text_only','mixed'):raise HTTPException(400,'Choose the Scripture scope.')
            patch['scripture_scope']=scope
        previous=target['record']; verify_unchanged=data.get('verify_unchanged')=='yes'
        def changed(key,value):
            old=previous.get(key)
            # The browser renders integer years as text and null text fields as
            # blank. Those round trips are not edits or new verification.
            if key in TEXT_FIELDS:return value!=('' if old is None else str(old).strip())
            return value!=old
        def displayed_fact(key,value):
            # Verification of blank controls cannot invent facts. Explicit
            # author absence and a section translation override have controls
            # that distinguish known absence from unknown or inherited values.
            if value:return True
            if key=='authors':return value==[] and data.get('authors_absent')=='yes'
            if key=='translators':return value==[] and target['is_section'] and data.get('translators_override')=='yes'
            return False
        project_id=data.get('project_id','').strip()
        if project_id:
            if len(project_id)>160:raise HTTPException(400,'That item identifier is not valid.')
            identifier(project_id)
        request_id = data.get('request_id', '').strip()
        if request_id:
            if len(request_id) > 160:
                raise HTTPException(400, 'That item identifier is not valid.')
            identifier(request_id)
        full_patch=dict(patch)
        normalized_form={
            'is_section':bool(target['is_section']),
            'text':text_fields,
            'roles':form_roles,
            'authors_absent':data.get('authors_absent')=='yes',
            'translators_override':bool(target['is_section'] and data.get('translators_override')=='yes'),
            'type':kind,
            'scripture_scope':scope,
            'verify_unchanged':verify_unchanged,
            'evidence':evidence,
            'project_id':project_id,
        }
        form_signature=stable('bibform',json.dumps(normalized_form,ensure_ascii=False,sort_keys=True,separators=(',',':')))
        if request_id and hasattr(library,'recover_annotation_request'):
            try:
                recovered=await call('recover_annotation_request',target_id,request_id,field='bibliography',submitted_patch=full_patch,evidence=evidence,request_signature=form_signature)
            except ProjectNotFoundError as exc:
                raise HTTPException(404,str(exc)) from None
            except WorkRecordIntegrityError as exc:
                raise HTTPException(409,str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400,str(exc)) from None
            if recovered is not None:
                if passage:return RedirectResponse('/cite/'+quote(identifier(passage),safe='')+'?saved=true',status_code=303)
                return RedirectResponse('/bibliography/'+quote(target_id,safe='')+'?saved=true',status_code=303)
        patch={key:value for key,value in full_patch.items() if changed(key,value) or verify_unchanged and displayed_fact(key,value)}
        if not patch:
            location='/bibliography/'+quote(target_id,safe='')+'?unchanged=true'
            if passage:location+='&passage='+quote(passage,safe='')
            return RedirectResponse(location,status_code=303)
        annotate_kwargs={}
        if project_id:
            annotate_kwargs.update(project_id=project_id,producer='reading_room_ui')
        if request_id:
            annotate_kwargs['request_id']=request_id
            if hasattr(library,'recover_annotation_request'):
                annotate_kwargs['request_signature']=form_signature
        try:
            await call('annotate',target_id,{'field':'bibliography','value':patch,'origin':'user','status':'confirmed','evidence':evidence},**annotate_kwargs)
        except ProjectNotFoundError as exc:
            raise HTTPException(404,str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409,str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from None
        if passage:return RedirectResponse('/cite/'+quote(identifier(passage),safe='')+'?saved=true',status_code=303)
        return RedirectResponse('/bibliography/'+quote(target_id,safe='')+'?saved=true',status_code=303)
