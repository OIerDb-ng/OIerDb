import React, { memo } from 'react';
import { Link } from 'react-router-dom';
import { Header, Segment } from 'semantic-ui-react';
import styles from './FAQ.module.less';
import { EmojiRenderer } from '@/components/EmojiRenderer';

const FAQ: React.FC = () => {
  return (
    <>
      <Header
        className={styles.header}
        block
        as="h4"
        content="常见问题"
        attached="top"
        icon="info"
      />
      <Segment attached="bottom">
        <h5>这是什么网站？</h5>
        <p>
          本网站名为「OIerDb」，是一个展示信息学竞赛选手获奖记录的数据库网站，还会对选手、学校等进行排名以供参考。数据库诞生在
          2018 年 2 月，有时也会咕咕咕的更新。
        </p>
        <p>
          OIerDb 原始数据不接受任何修改，除非是为了与{' '}
          <a href="https://www.noi.cn" target="_blank" rel="noreferrer">
            NOI 官网
          </a>{' '}
          保持一致。但学校和人的合并、拼音生成等其他问题可以通过在 GitHub 上{' '}
          <a
            href="https://github.com/OIerDb-ng/OIerDb/issues/new/choose"
            target="_blank"
            rel="noreferrer noopener"
          >
            发送 issue
          </a>{' '}
          的方式申请修改。
        </p>
        <h5>我能够做什么？</h5>
        <p>
          你能够在这个网站上查询选手的获奖记录，目前可以通过姓名、姓名首字母缩写、省份、年级、学校和奖项来进行查询。
        </p>
        <h5>如何按奖项筛选选手？</h5>
        <p>
          在首页「高级搜索」中打开「奖项筛选」，可以添加多组「比赛类型 + 年份 + 奖项」条件，并选择同时满足所有组（且）或满足任意一组（或）。
        </p>
        <p>
          如需更复杂的筛选，可以使用「<Link to="/custom-search">自定义搜索</Link>」编写 JavaScript 代码，页面内附有使用说明与示例。
        </p>
        <p>
          欢迎加入 OIerDb 用户 QQ 群：
          <a
            href="https://jq.qq.com/?_wv=1027&k=qcFzvx32"
            target="_blank"
            rel="noreferrer"
          >
            813305282
          </a>
          。
        </p>
        <p style={{ color: '#dc362e' }}>
          <EmojiRenderer>🌟</EmojiRenderer> 如果您觉得这个网站有所帮助，请在
          GitHub 上为{' '}
          <a
            href="https://github.com/OIerDb-ng/OIerDb"
            target="_blank"
            rel="noopener noreferrer"
          >
            OIerDb-ng/OIerDb
          </a>{' '}
          <b>点亮 Star</b>，谢谢！
        </p>
        <p>
          请保存我们的网址 <a href="https://oier.baoshuo.dev">https://oier.baoshuo.dev</a> 以便再次访问。
        </p>
      </Segment>
    </>
  );
};

export default memo(FAQ);
