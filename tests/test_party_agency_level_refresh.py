import pytest
from oa_knowledge.classification_refresh import improves


@pytest.mark.parametrize('scope,level', [('澄川市','市'), ('澄南省','省')])
def test_explicit_city_or_province_source_can_correct_only_the_wrong_district_label(scope, level):
    name = '中共'+scope+'委合成办公室'
    old = dict(archive_category_id='EXTERNAL', needs_review=False, archive_organization=name,
               source_organizations=[name], archive_region=scope, archive_agency='区委合成办公室')
    new = {**old, 'archive_agency':level+'委合成办公室'}
    assert improves(old, new)
    assert not improves(old, {**new, 'source_organizations':['中共澄川市星浦区委合成办公室']})
    assert not improves(old, {**new, 'archive_region':'另一个区域'})
    assert not improves(old, {**new, 'archive_agency':'市委另一个办公室'})
    assert not improves(old, {**new, 'needs_review':True})


def test_a_district_source_cannot_be_promoted_to_a_city():
    name='中共澄川市星浦区委合成办公室'
    old=dict(archive_category_id='EXTERNAL', needs_review=False, archive_organization=name,
             source_organizations=[name], archive_region='星浦区', archive_agency='区委合成办公室')
    assert not improves(old,{**old,'archive_agency':'市委合成办公室'})
