// Per-frame software H.264 decode time with libavcodec (threads=1, low delay).
// Usage: swdecode <file.h264> ; prints I-frame time and P-frame p50/p95/max in ms.
#include <libavcodec/avcodec.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
static double now_ms(void){struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);return t.tv_sec*1e3+t.tv_nsec/1e6;}
static int cmp(const void*a,const void*b){double x=*(double*)a,y=*(double*)b;return x<y?-1:x>y;}
int main(int argc,char**argv){
  FILE*f=fopen(argv[1],"rb");fseek(f,0,SEEK_END);long n=ftell(f);fseek(f,0,SEEK_SET);
  uint8_t*buf=malloc(n+AV_INPUT_BUFFER_PADDING_SIZE);fread(buf,1,n,f);memset(buf+n,0,AV_INPUT_BUFFER_PADDING_SIZE);
  const AVCodec*c=avcodec_find_decoder(AV_CODEC_ID_H264);AVCodecContext*ctx=avcodec_alloc_context3(c);
  ctx->thread_count=1;ctx->flags|=AV_CODEC_FLAG_LOW_DELAY;avcodec_open2(ctx,c,NULL);
  AVPacket*pkt=av_packet_alloc();AVFrame*fr=av_frame_alloc();
  double t[8192];int k=0,keys[8192];
  // Access units: non-VCL NALs glue to the next slice; a slice with first_mb_in_slice==0 starts a frame.
  long au=-1;int aukey=0;long i=0;
  #define FLUSH(endpos) do{ if(au>=0){ pkt->data=buf+au;pkt->size=(int)((endpos)-au); double s=now_ms(); avcodec_send_packet(ctx,pkt); while(avcodec_receive_frame(ctx,fr)==0){} t[k]=now_ms()-s; keys[k]=aukey; k++; au=-1; aukey=0; } }while(0)
  long lastvcl_end=-1; int invcl=0;
  while(i+3<n){
    if(buf[i]==0&&buf[i+1]==0&&buf[i+2]==1){
      long sc=(i>0&&buf[i-1]==0)?i-1:i; int type=buf[i+3]&0x1f;
      int vcl=(type==1||type==5); int firstmb0=vcl && (buf[i+4]&0x80); // ue(v)==0 -> leading bit 1
      if((!vcl&&invcl)||(vcl&&firstmb0&&invcl)) { FLUSH(sc); invcl=0; }
      if(au<0) au=sc;
      if(vcl){invcl=1; if(type==5)aukey=1;}
      i+=3;
    } else i++;
  }
  FLUSH(n);
  double P[4096];int np=0;double I=-1;for(int i=0;i<k;i++){if(keys[i]&&I<0)I=t[i];else P[np++]=t[i];}
  qsort(P,np,sizeof(double),cmp);
  printf("%s %dx%d frames=%d I=%.2fms P p50=%.3f p95=%.3f max=%.3f ms\n",argv[1],ctx->width,ctx->height,k,I,P[np/2],P[(int)(np*0.95)],P[np-1]);
  return 0;}
