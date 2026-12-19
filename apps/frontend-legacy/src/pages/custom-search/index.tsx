import React, { useState, useEffect } from 'react';
import { Table, Button } from 'semantic-ui-react';
import { Link } from 'react-router-dom';
import { Header, Segment, Message } from 'semantic-ui-react';
import Pagination from '@/components/Pagination';
import { Contest, OIer, School } from '@/libs/OIerDb';
import usePartialSearchParams from '@/utils/usePartialSearchParams';
import styles from './index.module.less';
import fixContestName from '@/utils/fixContestName';
import fixChineseSpace from '@/utils/fixChineseSpace';
import jsExtraLib from './OIerDb.js?raw';
import JSEditor from '@/components/JSEditor';

const CustomSearch: React.FC = () => {
  const [searchParams] = usePartialSearchParams();

  const page = Number(searchParams.get('page') || 1);
  const perPage = 30;

  const STORAGE_KEY = 'monaco-editor-content';

  const DEFAULT_EDITOR_CONTENT
    = `
/** @param {OIerDb} db */
export default (db) => {
  return db.oiers.filter((oier) => {
    return oier.ccf_level === 10;
  });
}
      `.trim() + '\n';

  const EXAMPLE_CODE = `/** @param {OIerDb} db */
export default (db) =>
  db.oiers.filter(oier =>
    oier.records.some(r =>
      r.contest.type === 'NOI' && r.contest.year === 2024 && r.level === '金牌'
    )
  );`.trim();

  const [filterCode, setFilterCode] = useState<string>(
    localStorage.getItem(STORAGE_KEY) || DEFAULT_EDITOR_CONTENT
  );
  const [runtimeError, setRuntimeError] = useState<string | null>(null);
  const [activeFilter, setActiveFilter] = useState<string>(filterCode);
  const [helpOpen, setHelpOpen] = useState(false);
  const [running, setRunning] = useState(false);
  const [runId, setRunId] = useState(0);

  const [filteredData, setFilteredData] = useState<{
    type: string;
    result: Array<OIer | Contest | School>;
  }>({ type: 'OIer', result: [] });

  useEffect(() => {
    const loadAsESModule = async (code: string) => {
      const blob = new Blob([code], { type: 'application/javascript' });
      const url = URL.createObjectURL(blob);
      const module = await import(/* @vite-ignore */ url);
      URL.revokeObjectURL(url);
      return module.default;
    };

    const loadData = async () => {
      setRuntimeError(null);

      if (!activeFilter.trim()) {
        return setFilteredData({ type: 'OIer', result: OIerDb.oiers });
      }

      try {
        type LoadModuleFunction = (OIerDbData) => Promise<any>; // eslint-disable-line @typescript-eslint/no-explicit-any

        const filter = await loadAsESModule(activeFilter);
        const result = await (filter as LoadModuleFunction)(OIerDb);

        for (const type of [OIer, Contest, School]) {
          if (result instanceof type) {
            return setFilteredData({ type: type.name, result: [result] });
          } else if (
            Array.isArray(result)
            && result.every(item => item instanceof type)
          ) {
            return setFilteredData({ type: type.name, result: result });
          }
        }

        throw new Error('Unexpected type of return value');
      } catch (err) {
        setRuntimeError(err.message);
        return setFilteredData({ type: 'OIer', result: OIerDb.oiers });
      }
    };

    loadData().finally(() => setRunning(false));
  }, [activeFilter, runId]);

  const runFilter = () => {
    setRunning(true);
    setActiveFilter(filterCode);
    setRunId(id => id + 1);
  };

  const handleEditorChange = (value: string) => {
    setFilterCode(value || '');
    setRuntimeError(null);
  };

  return (
    <>
      <Message info className={styles.help}>
        <Message.Header>
          <div className={styles.helpHeader}>
            <span>使用说明</span>
            <Button
              type="button"
              basic
              compact
              size="mini"
              onClick={() => setHelpOpen(open => !open)}
            >
              {helpOpen ? '收起' : '展开'}
            </Button>
          </div>
        </Message.Header>
        {helpOpen && (
          <>
            <Message.List>
              <Message.Item>
                在编辑器中编写并默认导出一个函数，参数为数据库对象 <code>db</code>；点击「运行」后，返回值会显示在下方表格中。
              </Message.Item>
              <Message.Item>
                函数需返回 <code>OIer</code>、<code>Contest</code> 或 <code>School</code> 的数组（或单个对象），
                分别对应 <code>db.oiers</code>、<code>db.contests</code>、<code>db.schools</code>。
              </Message.Item>
              <Message.Item>
                常用字段：选手有 <code>name</code>、<code>provinces</code>、<code>enroll_middle</code>、
                <code>oierdb_score</code>、<code>ccf_level</code>、<code>records</code>；每条记录有
                <code>contest.type</code>、<code>contest.year</code>、<code>level</code>、<code>score</code>、
                <code>rank</code>、<code>school.name</code>。编辑器会自动补全这些类型。
              </Message.Item>
              <Message.Item>
                代码仅保存在当前浏览器的本地存储中；清空编辑器后运行会返回全部选手，结果按每页 30 条分页展示。
              </Message.Item>
            </Message.List>
            <p>示例：筛选在指定年份的 NOI 中获得金牌的选手：</p>
            <pre className={styles.helpCode}>{EXAMPLE_CODE}</pre>
            <p>
              只需按「比赛类型 / 年份 / 奖项」组合条件时，也可以使用首页「高级搜索」中的「奖项筛选」，无需编写代码。
            </p>
          </>
        )}
      </Message>

      <Header
        className={styles.header}
        block
        as="h4"
        content="自定义搜索"
        attached="top"
        icon="code"
      />
      <Segment attached="bottom">
        <JSEditor
          storageKey={STORAGE_KEY}
          defaultValue={DEFAULT_EDITOR_CONTENT}
          jsExtraLib={jsExtraLib}
          onChange={handleEditorChange}
        />

        <Button
          onClick={runFilter}
          loading={running}
          disabled={running}
          style={{ marginTop: '10px', width: '100%' }}
        >
          运行
        </Button>

        {runtimeError && (
          <Message error style={{ marginTop: '10px' }}>
            <Message.Header>运行失败</Message.Header>
            <p>{runtimeError}</p>
            <p>请检查代码后重新点击「运行」。</p>
          </Message>
        )}
      </Segment>

      {filteredData.result.length === 0 && (
        <Message info style={{ marginTop: '10px' }}>
          没有符合条件的结果，请调整代码后重新运行。
        </Message>
      )}

      {/* OIer List */}
      {filteredData.type === 'OIer' && (
        <Table celled unstackable>
          <Table.Header>
            <Table.Row>
              <Table.HeaderCell width={1} textAlign="center">
                #
              </Table.HeaderCell>
              <Table.HeaderCell width={2} textAlign="center">
                全国排名
              </Table.HeaderCell>
              <Table.HeaderCell>姓名</Table.HeaderCell>
              <Table.HeaderCell width={3}>省份</Table.HeaderCell>
              <Table.HeaderCell width={2}>评分</Table.HeaderCell>
              <Table.HeaderCell width={2}>CCF 评级</Table.HeaderCell>
            </Table.Row>
          </Table.Header>
          <Table.Body>
            {(filteredData.result as OIer[])
              .slice(perPage * (page - 1), perPage * page)
              .map((oier, index) => (
                <Table.Row key={oier.uid}>
                  <Table.Cell textAlign="center">
                    {(page - 1) * perPage + index + 1}
                  </Table.Cell>
                  <Table.Cell textAlign="center">{oier.rank + 1}</Table.Cell>
                  <Table.Cell>
                    <Link to={`/oier/${oier.uid}`}>{oier.name}</Link>
                  </Table.Cell>
                  <Table.Cell>{oier.provinces.join('、')}</Table.Cell>
                  <Table.Cell>{oier.oierdb_score}</Table.Cell>
                  <Table.Cell>{oier.ccf_level}</Table.Cell>
                </Table.Row>
              ))}
          </Table.Body>
        </Table>
      )}

      {/* Contest List */}
      {filteredData.type == 'Contest' && (
        <Table celled unstackable>
          <Table.Header>
            <Table.Row>
              <Table.HeaderCell width={1} textAlign="center">
                #
              </Table.HeaderCell>
              <Table.HeaderCell width={2} textAlign="center">
                比赛编号
              </Table.HeaderCell>
              <Table.HeaderCell>名称</Table.HeaderCell>
              <Table.HeaderCell width={2}>参赛人数</Table.HeaderCell>
              <Table.HeaderCell width={2}>获奖人数</Table.HeaderCell>
            </Table.Row>
          </Table.Header>
          <Table.Body>
            {(filteredData.result as Contest[])
              .slice(perPage * (page - 1), perPage * page)
              .map((contest, index) => (
                <Table.Row key={contest.id}>
                  <Table.Cell textAlign="center">
                    {(page - 1) * perPage + index + 1}
                  </Table.Cell>
                  <Table.Cell textAlign="center">{contest.id + 1}</Table.Cell>
                  <Table.Cell>
                    <Link to={`/contest/${contest.id}`}>
                      {fixChineseSpace(fixContestName(contest.name))}
                    </Link>
                  </Table.Cell>
                  <Table.Cell>{contest.capacity ?? '-'}</Table.Cell>
                  <Table.Cell>{contest.contestants.length}</Table.Cell>
                </Table.Row>
              ))}
          </Table.Body>
        </Table>
      )}

      {/* School List */}
      {filteredData.type == 'School' && (
        <Table celled unstackable>
          <Table.Header>
            <Table.Row>
              <Table.HeaderCell width={1} textAlign="center">
                #
              </Table.HeaderCell>
              <Table.HeaderCell width={2} textAlign="center">
                全国排名
              </Table.HeaderCell>
              <Table.HeaderCell>学校</Table.HeaderCell>
              <Table.HeaderCell width={2}>省份</Table.HeaderCell>
              <Table.HeaderCell width={2}>评分</Table.HeaderCell>
            </Table.Row>
          </Table.Header>
          <Table.Body>
            {(filteredData.result as School[])
              .slice(perPage * (page - 1), perPage * page)
              .map((school, index) => (
                <Table.Row key={school.id}>
                  <Table.Cell textAlign="center">
                    {(page - 1) * perPage + index + 1}
                  </Table.Cell>
                  <Table.Cell textAlign="center">{school.rank + 1}</Table.Cell>
                  <Table.Cell>
                    <Link to={`/school/${school.id}`}>{school.name}</Link>
                  </Table.Cell>
                  <Table.Cell>{school.province}</Table.Cell>
                  <Table.Cell>{school.score}</Table.Cell>
                </Table.Row>
              ))}
          </Table.Body>
        </Table>
      )}

      <Pagination total={filteredData.result.length} perPage={perPage} />
    </>
  );
};

export default CustomSearch;
