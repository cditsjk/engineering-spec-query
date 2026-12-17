export interface HttpOptions {
  url: string;
  method?: string;
  body?: string;
  headers?: { [key: string]: string };
}
export interface HttpResult {
  status: number;
  body: string;
}
export declare class NativeHttpPlugin {
  request(options: HttpOptions): Promise<HttpResult>;
}
