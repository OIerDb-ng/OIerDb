import type { DbContest, DbOIer, DbRecord, DbSchool, DbSummary, Gender } from './interface';
import { normalizePositiveInteger } from './util';

export type AdapterType = 'http' | 'sqlite';

export interface RequestOptions {
  signal?: AbortSignal;
}

export interface PageParams {
  page?: number;
  perPage?: number;
}

export const DEFAULT_PAGE = 1;
export const DEFAULT_PER_PAGE = 20;
export const MAX_PER_PAGE = 100;

export interface NormalizedPage {
  page: number;
  perPage: number;
  offset: number;
}

export function normalizePageParams(params: PageParams = {}): NormalizedPage {
  const page = normalizePositiveInteger(params.page, DEFAULT_PAGE);
  const perPage = normalizePositiveInteger(params.perPage, DEFAULT_PER_PAGE, MAX_PER_PAGE);
  return { page, perPage, offset: (page - 1) * perPage };
}

export interface PaginationInfo {
  page: number;
  perPage: number;
  total: number;
  totalPages: number;
}

export interface ResultBase {
  version: string;
}

export interface StatusResult {
  ready: boolean;
  version: string | null;
}

export type SummaryResult = DbSummary;

export interface GetOIerResult extends ResultBase {
  oier: DbOIer;
  records: DbRecord[];
  schoolsMap: Record<number, DbSchool>;
  contestsMap: Record<number, DbContest>;
}

interface OIerCommonFilters {
  enrollMiddle?: number;
  gender?: Gender;
  province?: number;
}

export interface ListOIersQuery extends PageParams, OIerCommonFilters {
  name?: string;
  initials?: string;
}

export interface ListOIersResult extends ResultBase, PaginationInfo {
  oiers: DbOIer[];
}

export interface SearchOIersQuery extends PageParams, OIerCommonFilters {
  /** search 模糊匹配 name / initials */
  search: string;
}

export interface SearchOIersResult extends ResultBase, PaginationInfo {
  oiers: DbOIer[];
}

export interface GetSchoolResult extends ResultBase, PaginationInfo {
  school: DbSchool;
  records: DbRecord[];
  membersMap: Record<number, DbOIer>;
  contestsMap: Record<number, DbContest>;
}

interface SchoolCommonFilters {
  province?: number;
  city?: string;
}

export interface ListSchoolsQuery extends PageParams, SchoolCommonFilters {
  name?: string;
}

export interface ListSchoolsResult extends ResultBase, PaginationInfo {
  schools: DbSchool[];
}

export interface SearchSchoolsQuery extends PageParams, SchoolCommonFilters {
  /** search 模糊匹配 name */
  search: string;
}

export interface SearchSchoolsResult extends ResultBase, PaginationInfo {
  schools: DbSchool[];
}

export interface GetContestResult extends ResultBase, PaginationInfo {
  contest: DbContest;
  records: DbRecord[];
  oiersMap: Record<number, DbOIer>;
  schoolsMap: Record<number, DbSchool>;
}

interface ContestCommonFilters {
  type?: number;
  year?: number;
}

export interface ListContestsQuery extends PageParams, ContestCommonFilters {
  name?: string;
}

export interface ListContestsResult extends ResultBase, PaginationInfo {
  contests: DbContest[];
}

export interface SearchContestsQuery extends PageParams, ContestCommonFilters {
  /** search 模糊匹配 name */
  search: string;
}

export interface SearchContestsResult extends ResultBase, PaginationInfo {
  contests: DbContest[];
}

export interface IAdapterCore {
  readonly type: AdapterType;

  status(): Promise<StatusResult>;
}

export interface IAdapterOperations {
  summary(options?: RequestOptions): Promise<SummaryResult>;

  getOIer(uid: number, options?: RequestOptions): Promise<GetOIerResult | null>;
  listOIers(query: ListOIersQuery, options?: RequestOptions): Promise<ListOIersResult>;
  searchOIers(query: SearchOIersQuery, options?: RequestOptions): Promise<SearchOIersResult>;

  getSchool(id: number, pageParams?: PageParams, options?: RequestOptions): Promise<GetSchoolResult | null>;
  listSchools(query: ListSchoolsQuery, options?: RequestOptions): Promise<ListSchoolsResult>;
  searchSchools(query: SearchSchoolsQuery, options?: RequestOptions): Promise<SearchSchoolsResult>;

  getContest(id: number, pageParams?: PageParams, options?: RequestOptions): Promise<GetContestResult | null>;
  listContests(query: ListContestsQuery, options?: RequestOptions): Promise<ListContestsResult>;
  searchContests(query: SearchContestsQuery, options?: RequestOptions): Promise<SearchContestsResult>;
}

export interface IAdapter extends IAdapterCore, IAdapterOperations {}

export type AdapterOperation = keyof IAdapterOperations;

export type AdapterOperationResults = {
  [K in AdapterOperation]: Awaited<ReturnType<IAdapterOperations[K]>>;
};
