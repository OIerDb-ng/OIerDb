import { useEffect, useMemo, useState, useTransition } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  Header,
  Input,
  Segment,
  Checkbox,
  Form,
  Loader,
  Button,
  Dropdown,
  Icon,
} from 'semantic-ui-react';
import { useLocalStorage } from 'usehooks-ts';

import getGrade, { currentYear } from '@/utils/getGrade';
import compareGrades from '@/utils/compareGrades';
import {
  type OIer,
  genders,
  searchableGenderKeys,
  provincesWithId,
  contestTypes,
  awardLevels,
} from '@/libs/OIerDb';

import styles from './Search.module.less';
import CustomSearchIcon from './CustomSearchIcon';
import SearchResult from '@/components/SearchResult';

interface AwardGroup {
  type: string;
  year: string;
  award: string;
}

const awardLogicOptions = [
  { key: 'and', value: 'and', text: '且（同时满足所有组）' },
  { key: 'or', value: 'or', text: '或（满足任意一组）' },
];

const contestTypeOptions = contestTypes.map(type => ({
  key: type,
  value: type,
  text: type,
}));

const awardOptions = awardLevels.map(level => ({
  key: level,
  value: level,
  text: level,
}));

const emptyAwardGroup = (): AwardGroup => ({ type: '', year: '', award: '' });

const parseAwardGroups = (value: string): AwardGroup[] => {
  if (!value) return [emptyAwardGroup()];
  const groups = value.split(',').map((entry) => {
    const [type = '', year = '', award = ''] = entry.split('|');
    return { type, year, award };
  });
  return groups.length ? groups : [emptyAwardGroup()];
};

const serializeAwardGroups = (groups: AwardGroup[]) =>
  groups.map(group => [group.type, group.year, group.award].join('|')).join(',');

const Search: React.FC = () => {
  // Gender display
  const [displayGender] = useLocalStorage('display_gender', false);

  const [searchParams, _setSearchParams] = useSearchParams();

  const setSearchParams = (params: { [key: string]: string }) => {
    const _params = new URLSearchParams(searchParams.toString());
    Object.keys(params).forEach((key) => {
      _params.set(key, params[key]);
    });
    _setSearchParams(_params.toString(), {
      replace: true,
    });
  };

  const input = searchParams.get('query') || '';
  const setInput = (query: string) => setSearchParams({ query });

  const advanced = searchParams.get('advanced') === '1' || false;
  const setAdvanced = (advanced: boolean) =>
    setSearchParams({
      advanced: advanced ? '1' : '0',
      province: '',
      grade: '',
      school: '',
    });

  const provinces = useMemo(
    () =>
      Object.entries(provincesWithId).map(([id, province]) => ({
        key: id,
        value: province,
        text: `${province} (${id})`,
        content: province,
        label: { content: id, basic: true, size: 'mini' },
      })),
    []
  );

  const province = searchParams.get('province') || '';
  const setProvince = (province: string) => setSearchParams({ province });

  const grade = searchParams.get('grade') || '';
  const setGrade = (grade: string) => setSearchParams({ grade });

  const school = searchParams.get('school') || '';
  const setSchool = (school: string) => setSearchParams({ school });

  const gender = parseInt(searchParams.get('gender') || '0', 10) || 0;
  const setGender = (gender: number) =>
    setSearchParams({ gender: gender.toString() });

  const awardGroupsParam = searchParams.get('awards') || '';
  const awardGroups = useMemo(
    () => parseAwardGroups(awardGroupsParam),
    [awardGroupsParam]
  );
  const awardLogic: 'and' | 'or' = searchParams.get('awardLogic') === 'or'
    ? 'or'
    : 'and';

  const setAwardGroups = (groups: AwardGroup[]) =>
    setSearchParams({ awards: serializeAwardGroups(groups) });

  const activeAwardGroups = useMemo(
    () => awardGroups.filter(group => group.type || group.year || group.award),
    [awardGroups]
  );

  const [awardPanelOpen, setAwardPanelOpen] = useState(
    activeAwardGroups.length > 0
  );

  const contestYearOptions = useMemo(
    () =>
      [...new Set(OIerDb.contests.map(contest => contest.year))]
        .sort((a, b) => b - a)
        .map(year => ({
          key: year,
          value: year.toString(),
          text: year.toString(),
        })),
    []
  );

  const updateAwardGroup = (
    index: number,
    field: keyof AwardGroup,
    value: string
  ) =>
    setAwardGroups(
      awardGroups.map((group, i) =>
        i === index ? { ...group, [field]: value } : group
      )
    );

  const addAwardGroup = () =>
    setAwardGroups([...awardGroups, emptyAwardGroup()]);

  const removeAwardGroup = (index: number) =>
    setAwardGroups(awardGroups.filter((_, i) => i !== index));

  const clearAwardFilters = () =>
    setSearchParams({ awards: '', awardLogic: 'and' });

  const [isPending, startTransition] = useTransition();
  const [result, setResult] = useState<OIer[]>(null);

  useEffect(() => {
    setResult(null);

    startTransition(() => {
      let result: OIer[] = [];

      if (!advanced) {
        result = OIerDb.oiers.filter(
          oier => oier.lowered_name === input || oier.initials === input
        );
      } else if (!input && !grade && !school && !activeAwardGroups.length) {
        result = [];
      } else {
        result = OIerDb.oiers.filter((oier) => {
          let res = Boolean(
            input || province || grade || school || gender || activeAwardGroups.length
          );

          if (input) {
            res &&= oier.lowered_name === input || oier.initials === input;
          }
          if (province) {
            res &&= oier.provinces.includes(province);
          }
          if (grade) {
            res &&= oier.enroll_middle.toString() === grade;
          }
          if (school) {
            res &&= oier.records
              .map(record => record.school.name)
              .includes(school);
          }
          if (gender) {
            res &&= oier.gender == gender;
          }
          if (activeAwardGroups.length) {
            const matches = activeAwardGroups.map(group =>
              oier.records.some(record =>
                (!group.type || record.contest.type === group.type)
                && (!group.year || record.contest.year === Number(group.year))
                && (!group.award || record.level === group.award)
              )
            );
            res &&= awardLogic === 'or'
              ? matches.some(Boolean)
              : matches.every(Boolean);
          }

          return res;
        });
      }

      setResult(result);
    });
  }, [input, province, grade, school, advanced, gender, activeAwardGroups, awardLogic]);

  return (
    <>
      <Header
        className={styles.header}
        block
        as="h4"
        content="搜索"
        attached="top"
        icon="search"
      />

      <Segment attached="bottom">
        <div
          style={{
            marginBottom: '1em',
            display: 'flex',
            flexDirection: 'row-reverse',
            gap: '10px',
            alignItems: 'center',
          }}
        >
          <CustomSearchIcon />
          <Checkbox
            slider
            label="高级搜索"
            defaultChecked={advanced}
            onClick={(_, data) => setAdvanced(data.checked)}
          />
        </div>
        {!advanced
          ? (
              <Input
                fluid
                placeholder="键入学生姓名或其拼音首字母..."
                loading={isPending}
                onChange={(_, { value }) => setInput(value.toLowerCase())}
                spellCheck="false"
                defaultValue={input}
              />
            )
          : (
              <Form onSubmit={() => false}>
                <Form.Group widths="equal">
                  <Form.Input
                    label="姓名"
                    placeholder="姓名或姓名拼音首字母"
                    spellCheck="false"
                    onChange={(_, { value }) => setInput(value.toLowerCase())}
                    defaultValue={input}
                  />
                  <Form.Dropdown
                    label="省份"
                    placeholder="省份"
                    search
                    selection
                    clearable
                    options={provinces}
                    defaultValue={province}
                    onChange={(_, { value }) => setProvince(value as string)}
                  />
                  <Form.Dropdown
                    label="年级"
                    placeholder="年级"
                    search
                    selection
                    clearable
                    options={OIerDb.enroll_middle_years
                      .map(year => ({
                        key: year,
                        value: year,
                        text: getGrade(year, currentYear),
                      }))
                      .sort(compareGrades)}
                    defaultValue={grade}
                    onChange={(_, { value }) => setGrade(value as string)}
                  />
                  {displayGender && (
                    <Form.Dropdown
                      label="性别"
                      placeholder="性别"
                      selection
                      clearable
                      options={searchableGenderKeys.map(key => ({
                        key: key,
                        value: key,
                        text: genders[key],
                      }))}
                      defaultValue={gender || null}
                      onChange={(_, { value }) => setGender(value as number)}
                    />
                  )}
                </Form.Group>
                <Form.Input
                  label="学校"
                  placeholder="学校全称"
                  defaultValue={school}
                  onChange={(_, { value }) => setSchool(value)}
                />
                <div className={styles.awardFilter}>
                  <Button
                    type="button"
                    basic
                    fluid
                    className={styles.awardFilterToggle}
                    onClick={() => setAwardPanelOpen(open => !open)}
                  >
                    <Icon name={awardPanelOpen ? 'chevron up' : 'chevron down'} />
                    奖项筛选
                    {activeAwardGroups.length > 0 && (
                      <span className={styles.awardFilterSummary}>
                        （{activeAwardGroups.length} 组，{awardLogic === 'and' ? '且' : '或'}）
                      </span>
                    )}
                  </Button>
                  {awardPanelOpen && (
                    <>
                      <div className={styles.awardFilterHeader}>
                        <label>组合方式</label>
                        <Dropdown
                          selection
                          options={awardLogicOptions}
                          value={awardLogic}
                          onChange={(_, { value }) => setSearchParams({ awardLogic: value as 'and' | 'or' })}
                        />
                        <Button
                          type="button"
                          basic
                          compact
                          size="mini"
                          disabled={!activeAwardGroups.length}
                          onClick={clearAwardFilters}
                        >
                          <Icon name="erase" /> 清空
                        </Button>
                      </div>
                      {awardGroups.map((group, index) => (
                        <div className={styles.awardGroupRow} key={index}>
                          <Dropdown
                            className={styles.awardSelect}
                            placeholder="比赛类型"
                            search
                            selection
                            clearable
                            options={contestTypeOptions}
                            value={group.type || null}
                            onChange={(_, { value }) => updateAwardGroup(index, 'type', (value as string) || '')}
                          />
                          <Dropdown
                            className={styles.awardSelect}
                            placeholder="年份"
                            search
                            selection
                            clearable
                            options={contestYearOptions}
                            value={group.year || null}
                            onChange={(_, { value }) => updateAwardGroup(index, 'year', (value as string) || '')}
                          />
                          <Dropdown
                            className={styles.awardSelect}
                            placeholder="奖项"
                            search
                            selection
                            clearable
                            options={awardOptions}
                            value={group.award || null}
                            onChange={(_, { value }) => updateAwardGroup(index, 'award', (value as string) || '')}
                          />
                          <Button
                            type="button"
                            icon="trash"
                            basic
                            negative
                            disabled={awardGroups.length === 1}
                            onClick={() => removeAwardGroup(index)}
                          />
                        </div>
                      ))}
                      <Button type="button" basic onClick={addAwardGroup}>
                        <Icon name="plus" /> 添加一组
                      </Button>
                    </>
                  )}
                </div>
              </Form>
            )}
        {isPending
          ? (
              <Loader active inline="centered" style={{ marginTop: '1rem' }} />
            )
          : result?.length
            ? (
                <SearchResult result={result} />
              )
            : (
                <>
                  {input || province || grade || school || gender
                    || activeAwardGroups.length
                    ? (
                        <div style={{ paddingTop: '1rem' }}>
                          {gender || province
                            ? (
                                gender
                                  ? (
                                      '暂时不支持仅按照性别搜索选手。'
                                    )
                                  : (
                                      <>
                                        请访问「
                                        <Link to="/oiers">选手</Link>」页面查询某省的所有选手。
                                      </>
                                    )
                              )
                            : (
                                '未找到结果。'
                              )}
                        </div>
                      )
                    : (
                        <></>
                      )}
                </>
              )}
      </Segment>
    </>
  );
};

export default Search;
