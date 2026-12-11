from copy import deepcopy
import pytest
from evaluation.pilot_validation import validation_outcome


def test_outcome_only_includes_frozen_label_subset_and_keeps_conflict():
    response = {'fields': {'periods': [
        {'item_id':'PER-001', 'item_status':'present', 'review_required':True,
         'normalized_value':{'date_type':'conflict'}},
        {'item_id':'PER-002','item_status':'present','review_required':False,'normalized_value':{}}]}}
    original = deepcopy(response)
    result = validation_outcome('test', 'a'*64, response, {('periods','PER-001')})
    assert result['items'] == [{'field_name':'periods','item_id':'PER-001',
        'validation_decision':'review','review_required':True,'date_conflict':True,'value_state':'present'}]
    assert response == original
    rejected = validation_outcome('test', 'a'*64, response, {('periods','PER-001')}, failed=True)
    assert rejected['status'] == 'failure' and rejected['items'] == []


def test_unfrozen_label_blocks_before_v2_or_model_calls(tmp_path, monkeypatch):
    from evaluation import pilot_validation
    called = []
    def reject(*_):
        raise ValueError('not frozen')
    monkeypatch.setattr(pilot_validation, 'prepare_actual_validation_effect_inputs', reject)
    monkeypatch.setattr(pilot_validation, 'validate_grounding', lambda *_args, **_kwargs: called.append(True))
    with pytest.raises(ValueError, match='not frozen'):
        pilot_validation.replay_validation(tmp_path/'labels.json', tmp_path/'out.json')
    assert called == []
